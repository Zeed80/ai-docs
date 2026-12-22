"use client";

import { useState } from "react";
import { useToast } from "@/components/ui/primitives/Toast";
import { input } from "@/components/ui/primitives/tokens";
import {
  mayaCheckUpdate,
  mayaDismissJob,
  mayaInstallServer,
  mayaRetryApply,
  mayaUninstall,
  mayaUpdate,
  seppiaCheckUpdate,
  seppiaDismissJob,
  seppiaInstallServer,
  seppiaRetryApply,
  seppiaUninstall,
  seppiaUpdate,
  strataCheckUpdate,
  strataDismissJob,
  strataInstallServer,
  strataRetryApply,
  strataUninstall,
  strataUpdate,
} from "@/lib/models/api";
import type { StrataStatus } from "@/lib/models/types";
import { btnDanger, btnPrimary, btnSecondary, errText } from "./shared";

export function StrataEnginesTab({
  st,
  onStatus,
}: {
  st: StrataStatus;
  onStatus: (s: StrataStatus) => void;
}) {
  return (
    <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
      <StrataEngineCard st={st} onStatus={onStatus} />
      <MayaEngineCard st={st} onStatus={onStatus} />
      <SeppiaEngineCard st={st} onStatus={onStatus} />
    </div>
  );
}

function compareVer(a?: string | null, b?: string | null): number {
  const parse = (v?: string | null) =>
    (v ?? "")
      .replace(/^v/, "")
      .split(".")
      .map((p) => Number.parseInt(p, 10))
      .filter((n) => !Number.isNaN(n));
  const pa = parse(a);
  const pb = parse(b);
  const len = Math.max(pa.length, pb.length);
  for (let i = 0; i < len; i += 1) {
    const diff = (pa[i] ?? 0) - (pb[i] ?? 0);
    if (diff !== 0) return diff;
  }
  return 0;
}

function StrataEngineCard({
  st,
  onStatus,
}: {
  st: StrataStatus;
  onStatus: (s: StrataStatus) => void;
}) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [notes, setNotes] = useState(false);
  const [uninstall, setUninstall] = useState(false);
  const [wipe, setWipe] = useState(false);
  const [fromSource, setFromSource] = useState(false);
  const server = st.server ?? {
    current: null,
    latest: {},
    update_available: false,
    job: null,
  };
  const [archs, setArchs] = useState(
    server.current?.archs ?? server.default_archs ?? "86",
  );
  const job = server.job;
  const latest = server.latest ?? {};
  const target = fromSource
    ? (latest.version ?? server.current?.version)
    : (latest.image_version ?? latest.version);
  const willBuild = fromSource || latest.install_method === "build";
  const hasNewerPrebuilt =
    !fromSource &&
    latest.install_method === "build" &&
    !!latest.published_version &&
    (!server.current?.version ||
      compareVer(latest.published_version, server.current.version) > 0);
  const notCreated = st.phase === "not_created" && !server.current;
  const modelsGb = st.quants
    .filter((q) => q.installed && (q.engine ?? "strata") === "strata")
    .reduce((sum, q) => sum + (q.size_on_disk_gb ?? 0), 0);

  const run = async (
    fn: () => Promise<{ status: StrataStatus }>,
    ok: [string, string?],
    fail: string,
  ) => {
    setBusy(true);
    try {
      const r = await fn();
      onStatus(r.status);
      toast.ok(...ok);
      return true;
    } catch (e) {
      toast.error(fail, errText(e));
      return false;
    } finally {
      setBusy(false);
    }
  };

  const check = async () => {
    setBusy(true);
    try {
      const info = await strataCheckUpdate();
      onStatus({ ...st, server: info });
      if (info.latest?.error) toast.error("Проверка не удалась", info.latest.error);
      else
        toast.ok(
          info.update_available
            ? `Доступна Strata ${info.latest.image_version ?? info.latest.version}`
            : info.update_blocked
              ? `Вышла Strata ${info.latest.version}`
              : "Установлена последняя версия Strata",
          info.update_blocked ?? undefined,
        );
    } catch (e) {
      toast.error("Проверка не удалась", errText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="rounded border border-slate-800 bg-slate-900/40 p-3 space-y-2.5 text-xs">
      <div className="flex items-center justify-between gap-2">
        <div>
          <div className="text-sm font-medium text-slate-100">
            Strata{" "}
            <span className="font-mono text-xs text-slate-400">
              {server.current?.version ?? "не установлена"}
            </span>
            {server.current?.build_method === "source" && (
              <span className="ml-1.5 text-[10px] px-1.5 py-0.5 rounded bg-indigo-900/60 text-indigo-200 border border-indigo-800/60">
                из исходников
                {server.current.archs ? ` · sm_${server.current.archs}` : ""}
              </span>
            )}
          </div>
          <div className="text-slate-500">
            Qwen4 / Qwen3.8 / Swift / Coder / Qwen3.6 / Ornith / Ling-3.2 / Hy4 / Inkling
          </div>
        </div>
        {server.update_available && !job && (
          <span className="px-2 py-0.5 rounded bg-emerald-900/60 text-emerald-200">
            доступна {target}
          </span>
        )}
      </div>

      {!job && (
        <div className="space-y-1.5 rounded border border-slate-800/80 bg-slate-950/40 p-2">
          <label className="flex items-center gap-2 text-slate-300 cursor-pointer">
            <input
              type="checkbox"
              checked={fromSource}
              onChange={(e) => setFromSource(e.target.checked)}
            />
            Собрать из исходников (без готового образа)
          </label>
          {fromSource && (
            <div className="space-y-1 pl-5">
              <div className="flex items-center gap-2">
                <span className="text-slate-400">CUDA arch:</span>
                <input
                  type="text"
                  className={`${input} !w-36 !py-0.5 text-xs font-mono`}
                  value={archs}
                  onChange={(e) => setArchs(e.target.value)}
                  placeholder="86"
                />
              </div>
              <div className="text-[11px] text-slate-500">
                Компиляция C++/CUDA (strata, vision, hy4, inkling, ling32, q4_lite) под GPU (86=RTX 30, 89=RTX 40, 120=RTX 50).
              </div>
            </div>
          )}
          {!fromSource && server.update_available && latest.install_method === "build" && (
            <div className="text-[11px] text-amber-300/90 pl-5">
              Готового Docker-образа {target} в GHCR пока нет (последний готовый в GHCR:{" "}
              <span className="font-mono">{latest.published_version ?? "нет"}</span>) — образ будет
              упакован локально из готовых бинарных архивов релиза GitHub (без компиляции CUDA).
            </div>
          )}
        </div>
      )}

      {notCreated && !job && (
        <button
          type="button"
          className={btnPrimary}
          disabled={busy || !!st.docker_error}
          onClick={() =>
            void run(
              () =>
                strataInstallServer(
                  fromSource ? { from_source: true, archs } : undefined,
                ),
              [
                "Установка Strata началась",
                fromSource
                  ? "Компиляция из исходников в фоне"
                  : "Образ готовится в фоне",
              ],
              "Установка не запущена",
            )
          }
        >
          {fromSource ? "Установить Strata (из исходников)" : "Установить Strata"}
        </button>
      )}

      {!notCreated && !job && (
        <div className="flex flex-wrap items-center gap-2">
          {(server.update_available || fromSource) && (
            <button
              type="button"
              className={btnPrimary}
              disabled={busy}
              aria-label={`Обновить Strata до ${target}`}
              onClick={() =>
                void run(
                  () =>
                    strataUpdate(
                      fromSource ? { from_source: true, archs } : undefined,
                    ),
                  [
                    fromSource
                      ? `Сборка Strata ${target ?? ""} из исходников началась`
                      : `Обновление Strata до ${target} началось`,
                    willBuild
                      ? "Сборка образа в фоне"
                      : "Скачивание образа в фоне",
                  ],
                  "Обновление не запущено",
                )
              }
            >
              {fromSource && !server.update_available
                ? `Пересобрать ${target ?? ""} из исходников`
                : fromSource
                  ? `Обновить до ${target} (из исходников)`
                  : latest.install_method === "build"
                    ? `Обновить до ${target} (из пакетов релиза)`
                    : `Обновить до ${target} (готовый образ)`}
            </button>
          )}
          {hasNewerPrebuilt && (
            <button
              type="button"
              className={btnSecondary}
              disabled={busy}
              onClick={() =>
                void run(
                  () => strataUpdate({ prefer_prebuilt: true }),
                  [
                    `Скачивание готового образа Strata ${latest.published_version} началось`,
                    "Загрузка из GHCR в фоне",
                  ],
                  "Обновление не запущено",
                )
              }
            >
              Скачать готовый {latest.published_version} (GHCR)
            </button>
          )}
          <button
            type="button"
            className={btnSecondary}
            disabled={busy}
            onClick={() => void check()}
          >
            Проверить обновления
          </button>
          {latest.notes && (
            <button
              type="button"
              className="text-blue-300 hover:text-blue-200"
              onClick={() => setNotes(!notes)}
            >
              {notes ? "Скрыть заметки" : "Что нового"}
            </button>
          )}
          <button
            type="button"
            className="ml-auto text-red-400 hover:text-red-300"
            onClick={() => setUninstall(!uninstall)}
          >
            Удалить…
          </button>
        </div>
      )}

      {server.update_blocked && !job && (
        <div className="text-amber-300">{server.update_blocked}</div>
      )}

      {notes && latest.notes && (
        <pre className="text-[11px] leading-snug bg-slate-950 border border-slate-800 rounded p-2 max-h-40 overflow-auto whitespace-pre-wrap break-words text-slate-300">
          {latest.notes}
        </pre>
      )}

      {job && (
        <div className="space-y-2 rounded border border-slate-700 p-2">
          <div className="text-slate-200">
            {job.stage === "building" &&
              (job.method === "source"
                ? `Компилируется из C++/CUDA-исходников образ Strata ${job.version ?? ""}…`
                : job.method === "build"
                  ? `Упаковывается образ Strata ${job.version ?? ""} из бинарных пакетов релиза (готового образа в GHCR ещё нет)…`
                  : `Скачивается готовый образ Strata ${job.version ?? ""} из GHCR…`)}
            {job.stage === "built" && "Образ готов, применяю…"}
            {job.stage === "failed" &&
              `Ошибка сборки/скачивания ${job.version ?? ""} (код ${job.exit_code})`}
            {job.stage === "apply_failed" &&
              `Образ готов, но не применён: ${job.error}`}
          </div>
          {job.log_tail.length > 0 && (
            <pre className="text-[11px] font-mono bg-slate-950 border border-slate-800 rounded p-2 max-h-32 overflow-auto whitespace-pre-wrap break-all text-slate-400">
              {job.log_tail.join("\n")}
            </pre>
          )}
          <div className="flex flex-wrap gap-2">
            {job.stage === "apply_failed" && (
              <button
                className={btnPrimary}
                disabled={busy}
                onClick={() =>
                  void run(strataRetryApply, ["Повторяю"], "Не удалось")
                }
              >
                Применить ещё раз
              </button>
            )}
            <button
              className={btnSecondary}
              disabled={busy}
              onClick={() =>
                void run(strataDismissJob, ["Остановлено / скрыто"], "Не удалось")
              }
            >
              {job.stage === "building" ? "Остановить" : "Скрыть"}
            </button>
          </div>
        </div>
      )}

      {uninstall && (
        <div className="space-y-2 rounded border border-red-900 bg-red-950/30 p-2.5 text-red-100">
          <div>Удалить контейнер и образы Strata?</div>
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={wipe}
              onChange={(e) => setWipe(e.target.checked)}
            />
            Удалить и скачанные модели (~{Math.round(modelsGb)} ГБ)
          </label>
          <div className="flex gap-2">
            <button
              className={btnDanger}
              disabled={busy}
              onClick={async () => {
                const ok = await run(
                  () => strataUninstall(wipe),
                  ["Strata удалена"],
                  "Не удалось удалить",
                );
                if (ok) setUninstall(false);
              }}
            >
              {busy ? "Удаляю…" : "Удалить Strata"}
            </button>
            <button
              className={btnSecondary}
              disabled={busy}
              onClick={() => setUninstall(false)}
            >
              Отмена
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

function MayaEngineCard({
  st,
  onStatus,
}: {
  st: StrataStatus;
  onStatus: (s: StrataStatus) => void;
}) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [archs, setArchs] = useState(st.maya_server?.cuda_archs ?? "86");
  const [uninstall, setUninstall] = useState(false);
  const [wipe, setWipe] = useState(false);

  const maya = st.maya_server ?? {
    installed: false,
    current: null,
    latest: {},
    update_available: false,
    job: null,
  };
  const job = maya.job;
  const latest = maya.latest ?? {};
  const target = latest.image_version ?? latest.version;

  const run = async (
    fn: () => Promise<{ status: StrataStatus }>,
    ok: [string, string?],
    fail: string,
  ) => {
    setBusy(true);
    try {
      const r = await fn();
      onStatus(r.status);
      toast.ok(...ok);
      return true;
    } catch (e) {
      toast.error(fail, errText(e));
      return false;
    } finally {
      setBusy(false);
    }
  };

  const check = async () => {
    setBusy(true);
    try {
      const info = await mayaCheckUpdate();
      onStatus({ ...st, maya_server: info });
      if (info.latest?.error) toast.error("Проверка не удалась", info.latest.error);
      else
        toast.ok(
          info.update_available
            ? `Доступна Project Maya ${info.latest.version}`
            : "Установлена последняя версия Project Maya",
        );
    } catch (e) {
      toast.error("Проверка не удалась", errText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="rounded border border-purple-900/50 bg-slate-900/40 p-3 space-y-2.5 text-xs">
      <div className="flex items-center justify-between gap-2">
        <div>
          <div className="text-sm font-medium text-slate-100">
            Project Maya{" "}
            <span className="font-mono text-xs text-slate-400">
              {maya.installed
                ? (maya.current?.version ?? "установлена")
                : "не установлена"}
            </span>
          </div>
          <div className="text-slate-500">
            Форк mw00/project-maya: DeepSeek-V4.1, GLM-5.3, MiniMax-M3.1,
            Ling-3.2, Qwen4, Hy4, Inkling, NemoChonk (общий том моделей со Strata)
          </div>
        </div>
        {maya.update_available && !job && (
          <span className="px-2 py-0.5 rounded bg-purple-900/60 text-purple-200">
            доступна {target}
          </span>
        )}
      </div>

      {!maya.installed && !job && (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2">
            <label className="flex items-center gap-1.5 text-slate-300">
              CUDA arch:
              <input
                type="text"
                className={`${input} !w-24 !py-1 text-xs font-mono`}
                value={archs}
                onChange={(e) => setArchs(e.target.value)}
                title="86 для RTX 3090; несколько через точку с запятой (например 86;89)"
              />
            </label>
            <button
              type="button"
              className={btnPrimary}
              disabled={busy || !!st.docker_error}
              onClick={() =>
                void run(
                  () => mayaInstallServer(archs),
                  [
                    `Сборка Project Maya ${target ?? ""} началась`,
                    "Первая компиляция CUDA занимает ~10–20 мин в фоне (с ccache)",
                  ],
                  "Сборка Project Maya не запущена",
                )
              }
            >
              Установить Project Maya {target ? `(${target})` : ""}
            </button>
          </div>
          <div className="text-slate-500">
            Собирается локально из релиза с кэшем ccache. Работа Strata и Ollama
            во время сборки не прерывается.
          </div>
        </div>
      )}

      {maya.installed && !job && maya.rebuild_needed && (
        <div className="rounded border border-amber-800/70 bg-amber-950/30 p-2 text-amber-200 space-y-1">
          <div>
            В текущем образе Project Maya отсутствуют бинарники новых движков:{" "}
            <span className="font-mono">
              {(maya.missing_engines ?? []).join(", ")}
            </span>
            . Пересоберите образ, чтобы запускать новые модели.
          </div>
        </div>
      )}

      {maya.installed && !job && (
        <div className="flex flex-wrap items-center gap-2">
          {maya.update_available && (
            <button
              type="button"
              className={btnPrimary}
              disabled={busy}
              onClick={() =>
                void run(
                  () => mayaUpdate({ archs }),
                  [
                    `Обновление Project Maya до ${target} началось`,
                    "Пересборка с ccache в фоне",
                  ],
                  "Обновление не запущено",
                )
              }
            >
              Обновить до {target}
            </button>
          )}
          {!maya.update_available && maya.rebuild_needed && (
            <button
              type="button"
              className={btnPrimary}
              disabled={busy}
              onClick={() =>
                void run(
                  () => mayaUpdate({ archs, force: true }),
                  [
                    `Пересборка Project Maya ${maya.current?.version ?? ""} начата`,
                    "Компиляция недостающих движков с ccache в фоне",
                  ],
                  "Пересборка не запущена",
                )
              }
            >
              Пересобрать образ
            </button>
          )}
          <button
            type="button"
            className={btnSecondary}
            disabled={busy}
            onClick={() => void check()}
          >
            Проверить обновления
          </button>
          <button
            type="button"
            className="ml-auto text-red-400 hover:text-red-300"
            onClick={() => setUninstall(!uninstall)}
          >
            Удалить…
          </button>
        </div>
      )}

      {job && (
        <div className="space-y-2 rounded border border-purple-800/60 p-2">
          <div className="text-slate-200">
            {job.stage === "building" &&
              `Собирается образ Project Maya ${job.version ?? ""}…`}
            {job.stage === "built" && "Образ готов, создаю контейнер…"}
            {job.stage === "failed" &&
              `Сборка Project Maya ${job.version ?? ""} не удалась (код ${job.exit_code})`}
            {job.stage === "apply_failed" &&
              `Образ готов, но не применён: ${job.error}`}
          </div>
          {job.log_tail.length > 0 && (
            <pre className="text-[11px] font-mono bg-slate-950 border border-slate-800 rounded p-2 max-h-32 overflow-auto whitespace-pre-wrap break-all text-slate-400">
              {job.log_tail.join("\n")}
            </pre>
          )}
          <div className="flex flex-wrap gap-2">
            {job.stage === "apply_failed" && (
              <button
                className={btnPrimary}
                disabled={busy}
                onClick={() =>
                  void run(mayaRetryApply, ["Повторяю"], "Не удалось")
                }
              >
                Применить ещё раз
              </button>
            )}
            <button
              className={btnSecondary}
              disabled={busy}
              onClick={() =>
                void run(mayaDismissJob, ["Остановлено / скрыто"], "Не удалось")
              }
            >
              {job.stage === "building" ? "Остановить сборку" : "Скрыть"}
            </button>
          </div>
        </div>
      )}

      {uninstall && (
        <div className="space-y-2 rounded border border-red-900 bg-red-950/30 p-2.5 text-red-100">
          <div>Удалить контейнер и образы Project Maya?</div>
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={wipe}
              onChange={(e) => setWipe(e.target.checked)}
            />
            Удалить также конфиги и паки Maya (модели Strata не затрагиваются)
          </label>
          <div className="flex gap-2">
            <button
              className={btnDanger}
              disabled={busy}
              onClick={async () => {
                const ok = await run(
                  () => mayaUninstall(wipe),
                  ["Project Maya удалена"],
                  "Не удалось удалить",
                );
                if (ok) setUninstall(false);
              }}
            >
              {busy ? "Удаляю…" : "Удалить Project Maya"}
            </button>
            <button
              className={btnSecondary}
              disabled={busy}
              onClick={() => setUninstall(false)}
            >
              Отмена
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

function SeppiaEngineCard({
  st,
  onStatus,
}: {
  st: StrataStatus;
  onStatus: (s: StrataStatus) => void;
}) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [notes, setNotes] = useState(false);
  const [fromSource, setFromSource] = useState(false);
  const seppia = st.seppia_server ?? {
    installed: false,
    current: null,
    latest: {},
    update_available: false,
    job: null,
  };
  const [archs, setArchs] = useState(
    seppia.current?.archs ?? seppia.cuda_archs ?? seppia.default_archs ?? "86",
  );
  const [uninstall, setUninstall] = useState(false);
  const [wipe, setWipe] = useState(false);

  const job = seppia.job;
  const latest = seppia.latest ?? {};
  const target = latest.image_version ?? latest.version;

  const run = async (
    fn: () => Promise<{ status: StrataStatus }>,
    ok: [string, string?],
    fail: string,
  ) => {
    setBusy(true);
    try {
      const r = await fn();
      onStatus(r.status);
      toast.ok(...ok);
      return true;
    } catch (e) {
      toast.error(fail, errText(e));
      return false;
    } finally {
      setBusy(false);
    }
  };

  const check = async () => {
    setBusy(true);
    try {
      const info = await seppiaCheckUpdate();
      onStatus({ ...st, seppia_server: info });
      if (info.latest?.error) {
        toast.error("Проверка не удалась", info.latest.error);
      } else {
        toast.ok(
          info.update_available
            ? `Доступна Seppia ${info.latest.image_version ?? info.latest.version}`
            : info.update_blocked
              ? `Вышла Seppia ${info.latest.version}`
              : "Установлена последняя версия Seppia",
          info.update_blocked ?? undefined,
        );
      }
    } catch (e) {
      toast.error("Проверка не удалась", errText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="rounded border border-amber-800/50 bg-slate-900/40 p-3 space-y-2.5 text-xs">
      <div className="flex items-center justify-between gap-2">
        <div>
          <div className="text-sm font-medium text-slate-100">
            Seppia{" "}
            <span className="font-mono text-xs text-slate-400">
              {seppia.installed
                ? (seppia.current?.version ?? "установлена")
                : "не установлена"}
            </span>
            {seppia.installed && (
              <span
                className={`ml-1.5 text-[10px] px-1.5 py-0.5 rounded border ${
                  seppia.current?.build_method === "source"
                    ? "bg-indigo-900/60 text-indigo-200 border-indigo-800/60"
                    : "bg-amber-900/60 text-amber-200 border-amber-700/60"
                }`}
              >
                {seppia.current?.build_method === "source"
                  ? `из исходников${seppia.current.archs ? ` · sm_${seppia.current.archs}` : ""}`
                  : "prebuilt"}
              </span>
            )}
          </div>
          <div className="text-slate-500">
            Bare-metal C++20/CUDA (0 Python): Qwen4, NemoChonk, Inkling-2,
            Qwen3.6, DeepSeek-V4.1 · SealKV до 1M · DFlash2/MTP · общий том
            моделей
          </div>
        </div>
        {seppia.update_available && !job && (
          <span className="px-2 py-0.5 rounded bg-amber-900/60 text-amber-200">
            доступна {target}
          </span>
        )}
      </div>

      {!job && (
        <div className="space-y-1.5 rounded border border-slate-800/80 bg-slate-950/40 p-2">
          <label className="flex items-center gap-2 text-slate-300 cursor-pointer">
            <input
              type="checkbox"
              checked={fromSource}
              onChange={(e) => setFromSource(e.target.checked)}
            />
            Собрать из исходников (под свою CUDA arch)
          </label>
          {fromSource ? (
            <div className="space-y-1 pl-5">
              <div className="flex items-center gap-2">
                <span className="text-slate-400">CUDA arch:</span>
                <input
                  type="text"
                  className={`${input} !w-36 !py-0.5 text-xs font-mono`}
                  value={archs}
                  onChange={(e) => setArchs(e.target.value)}
                  placeholder="86"
                  title="86 для RTX 3090; несколько через точку с запятой (например 86;89)"
                />
              </div>
              <div className="text-[11px] text-slate-500">
                Компиляция C++20/CUDA из исходников sfumato-ai/seppia под ваш
                GPU (86=RTX 30, 89=RTX 40, 120=RTX 50).
              </div>
            </div>
          ) : (
            <div className="text-[11px] text-slate-500 pl-5">
              Быстрая установка готового бинарника с проверкой SHA-256.
            </div>
          )}
        </div>
      )}

      {!seppia.installed && !job && (
        <button
          type="button"
          className={btnPrimary}
          disabled={busy || !!st.docker_error}
          onClick={() =>
            void run(
              () =>
                seppiaInstallServer(
                  fromSource
                    ? { fromSource: true, archs }
                    : { fromSource: false },
                ),
              [
                `Установка Seppia ${target ?? ""} началась`.trim(),
                fromSource
                  ? "Компиляция C++20/CUDA из исходников в фоне"
                  : "Скачивание готового бинарника и проверка SHA-256 в фоне",
              ],
              "Установка Seppia не запущена",
            )
          }
        >
          {fromSource ? "Установить Seppia (из исходников)" : "Установить Seppia"}
        </button>
      )}

      {seppia.installed && !job && (
        <div className="flex flex-wrap items-center gap-2">
          {(seppia.update_available || fromSource) && (
            <button
              type="button"
              className={btnPrimary}
              disabled={busy}
              onClick={() =>
                void run(
                  () =>
                    seppiaUpdate(
                      fromSource
                        ? {
                            fromSource: true,
                            archs,
                            force: !seppia.update_available,
                          }
                        : { fromSource: false },
                    ),
                  [
                    fromSource && !seppia.update_available
                      ? `Пересборка Seppia ${target ?? ""} началась`
                      : `Обновление Seppia до ${target ?? "последней"} началось`,
                    fromSource
                      ? "Компиляция C++20/CUDA в фоне"
                      : "Установка готового бинарника с проверкой SHA-256 в фоне",
                  ],
                  "Обновление Seppia не запущено",
                )
              }
            >
              {fromSource && !seppia.update_available
                ? `Пересобрать ${target ?? ""} из исходников`
                : `Обновить до ${target ?? "последней"}`}
            </button>
          )}
          <button
            type="button"
            className={btnSecondary}
            disabled={busy}
            onClick={() => void check()}
          >
            Проверить обновления
          </button>
          {latest.notes && (
            <button
              type="button"
              className="text-blue-300 hover:text-blue-200"
              onClick={() => setNotes(!notes)}
            >
              {notes ? "Скрыть заметки" : "Что нового"}
            </button>
          )}
          <button
            type="button"
            className="ml-auto text-red-400 hover:text-red-300"
            onClick={() => setUninstall(!uninstall)}
          >
            Удалить…
          </button>
        </div>
      )}

      {seppia.update_blocked && !job && (
        <div className="text-amber-300">{seppia.update_blocked}</div>
      )}

      {notes && latest.notes && (
        <pre className="text-[11px] leading-snug bg-slate-950 border border-slate-800 rounded p-2 max-h-40 overflow-auto whitespace-pre-wrap break-words text-slate-300">
          {latest.notes}
        </pre>
      )}

      {job && (
        <div className="space-y-2 rounded border border-amber-800/60 p-2">
          <div className="text-slate-200">
            {job.stage === "building" &&
              (job.method === "source"
                ? `Компилируется из C++20/CUDA-исходников образ Seppia ${job.version ?? ""}…`
                : `Готовится образ Seppia ${job.version ?? ""} (готовый бинарник + SHA-256)…`)}
            {job.stage === "built" && "Образ готов, создаю контейнер…"}
            {job.stage === "failed" &&
              `Установка Seppia ${job.version ?? ""} не удалась (код ${job.exit_code})`}
            {job.stage === "apply_failed" &&
              `Образ готов, но не применён: ${job.error}`}
          </div>
          {job.log_tail.length > 0 && (
            <pre className="text-[11px] font-mono bg-slate-950 border border-slate-800 rounded p-2 max-h-32 overflow-auto whitespace-pre-wrap break-all text-slate-400">
              {job.log_tail.join("\n")}
            </pre>
          )}
          <div className="flex flex-wrap gap-2">
            {job.stage === "apply_failed" && (
              <button
                type="button"
                className={btnPrimary}
                disabled={busy}
                onClick={() =>
                  void run(seppiaRetryApply, ["Повторяю"], "Не удалось")
                }
              >
                Применить ещё раз
              </button>
            )}
            <button
              type="button"
              className={btnSecondary}
              disabled={busy}
              onClick={() =>
                void run(seppiaDismissJob, ["Остановлено / скрыто"], "Не удалось")
              }
            >
              {job.stage === "building" ? "Остановить сборку" : "Скрыть"}
            </button>
          </div>
        </div>
      )}

      {uninstall && (
        <div className="space-y-2 rounded border border-red-900 bg-red-950/30 p-2.5 text-red-100">
          <div>Удалить контейнер и образы Seppia?</div>
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={wipe}
              onChange={(e) => setWipe(e.target.checked)}
            />
            Удалить также кэши и конфиги Seppia (общие веса моделей Strata /
            Maya не затрагиваются)
          </label>
          <div className="flex gap-2">
            <button
              type="button"
              className={btnDanger}
              disabled={busy}
              onClick={async () => {
                const ok = await run(
                  () => seppiaUninstall(wipe),
                  ["Seppia удалена"],
                  "Не удалось удалить",
                );
                if (ok) setUninstall(false);
              }}
            >
              {busy ? "Удаляю…" : "Удалить Seppia"}
            </button>
            <button
              type="button"
              className={btnSecondary}
              disabled={busy}
              onClick={() => setUninstall(false)}
            >
              Отмена
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
