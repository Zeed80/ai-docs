"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { takePendingShare } from "@/lib/mobile-share-store";
import { documents } from "@/lib/api-client";
import { emailApi } from "@/app/email/_components/api";
import { enqueueUpload } from "@/lib/offline-queue";
import { useAgentName } from "@/lib/agent-name";

const DOC_TYPES = [
  { value: "", label: "Определить автоматически" },
  { value: "invoice", label: "Счёт" },
  { value: "letter", label: "Письмо" },
  { value: "contract", label: "Договор" },
  { value: "commercial_offer", label: "КП" },
  { value: "act", label: "Акт" },
  { value: "waybill", label: "Накладная" },
  { value: "drawing", label: "Чертёж" },
  { value: "other", label: "Прочее" },
];

type ShareTarget = "document" | "email" | "assistant";

/** Confirmation screen for files/text shared into the app from other apps. */
export default function SharePage() {
  const router = useRouter();
  const agentName = useAgentName();
  const [files, setFiles] = useState<File[]>([]);
  const [sharedText, setSharedText] = useState<string>("");
  const [sharedTitle, setSharedTitle] = useState<string>("");
  const [docType, setDocType] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [target, setTarget] = useState<ShareTarget>("document");

  useEffect(() => {
    const shared = takePendingShare();
    const hasFiles = Boolean(shared && shared.files.length > 0);
    const hasText = Boolean(shared && shared.text && shared.text.trim().length > 0);
    if (!shared || (!hasFiles && !hasText)) {
      router.replace("/documents");
      return;
    }
    setFiles(shared.files);
    if (shared.text) setSharedText(shared.text.trim());
    if (shared.title) setSharedTitle(shared.title.trim());
    if (!hasFiles && hasText) {
      setTarget("assistant");
    }
  }, [router]);

  async function attachToEmail() {
    setBusy(true);
    setError(null);
    try {
      const ids: string[] = [];
      for (const f of files) {
        const staged = await emailApi.uploadAttachment(f);
        ids.push(staged.id);
      }
      sessionStorage.setItem("email:pending-attachments", JSON.stringify(ids));
      router.replace("/email?compose=1");
    } catch (e) {
      console.error(e);
      setError("Не удалось приложить к письму. Попробуйте ещё раз.");
      setBusy(false);
    }
  }

  async function askAssistant() {
    setBusy(true);
    setError(null);
    try {
      const uploadedRefs: string[] = [];
      for (const f of files) {
        const res = await documents.ingest(f, "mobile_share", {
          requestedDocType: docType || undefined,
        });
        if (res?.id) {
          uploadedRefs.push(`@документ:${res.id} (${f.name})`);
        }
      }
      const parts: string[] = [];
      if (note.trim()) {
        parts.push(note.trim());
      } else if (uploadedRefs.length > 0) {
        parts.push("Разбери переданные файлы и выдели ключевую информацию:");
      } else {
        parts.push("Разбери переданное сообщение:");
      }
      if (uploadedRefs.length > 0) parts.push(uploadedRefs.join(", "));
      if (sharedTitle) parts.push(`Заголовок: ${sharedTitle}`);
      if (sharedText) parts.push(sharedText);

      sessionStorage.setItem(
        "aidocs:pending-ask",
        JSON.stringify({ text: parts.join("\n\n") }),
      );
      router.replace("/assistant");
    } catch (e) {
      console.error(e);
      setError("Не удалось передать запрос. Проверьте сеть и попробуйте ещё раз.");
      setBusy(false);
    }
  }

  async function submit() {
    if (busy || (!files.length && !sharedText)) return;
    if (target === "email") {
      await attachToEmail();
      return;
    }
    if (target === "assistant") {
      await askAssistant();
      return;
    }
    setBusy(true);
    setError(null);
    try {
      let firstId: string | undefined;
      let queued = 0;
      for (const f of files) {
        if (typeof navigator !== "undefined" && !navigator.onLine) {
          await enqueueUpload(f, {
            source: "mobile_share",
            requestedDocType: docType || undefined,
          });
          queued++;
          continue;
        }
        try {
          const res = await documents.ingest(f, "mobile_share", {
            requestedDocType: docType || undefined,
          });
          firstId = firstId ?? (res?.id as string | undefined);
        } catch {
          await enqueueUpload(f, {
            source: "mobile_share",
            requestedDocType: docType || undefined,
          });
          queued++;
        }
      }
      if (queued > 0 && !firstId) {
        router.replace("/documents");
        return;
      }
      router.replace(firstId ? `/documents/${firstId}` : "/documents");
    } catch (e) {
      console.error(e);
      setError("Не удалось загрузить. Попробуйте ещё раз.");
      setBusy(false);
    }
  }

  const canSubmit =
    !busy && (target === "assistant" ? files.length > 0 || Boolean(sharedText) : files.length > 0);

  return (
    <div className="mx-auto flex min-h-screen max-w-md flex-col gap-4 p-4">
      <h1 className="text-lg font-semibold text-slate-100">
        Загрузить в AI-DOCS
      </h1>

      {files.length > 0 && (
        <ul className="divide-y divide-slate-700 rounded-lg border border-slate-700 bg-slate-800/50">
          {files.map((f, i) => (
            <li key={i} className="flex items-center gap-3 p-3 text-sm">
              <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded bg-slate-700 text-slate-300">
                📄
              </span>
              <span className="flex-1 truncate text-slate-200">{f.name}</span>
              <span className="text-xs text-slate-400">
                {(f.size / 1024).toFixed(0)} КБ
              </span>
            </li>
          ))}
        </ul>
      )}

      {(sharedTitle || sharedText) && (
        <div className="rounded-lg border border-slate-700 bg-slate-800/50 p-3 text-sm space-y-1">
          {sharedTitle && (
            <div className="font-medium text-slate-100">{sharedTitle}</div>
          )}
          {sharedText && (
            <p className="whitespace-pre-wrap break-words text-xs text-slate-300 max-h-40 overflow-y-auto">
              {sharedText}
            </p>
          )}
        </div>
      )}

      <div className="grid grid-cols-3 gap-2">
        {(
          [
            ["document", "В документы", files.length === 0],
            ["email", "К письму", files.length === 0],
            ["assistant", `В чат (${agentName})`, false],
          ] as const
        ).map(([value, label, disabled]) => (
          <button
            key={value}
            type="button"
            disabled={disabled}
            onClick={() => setTarget(value)}
            className={`min-h-11 rounded-lg border px-2 py-2 text-xs font-medium disabled:opacity-40 ${
              target === value
                ? "border-sky-500 bg-sky-600/20 text-sky-200"
                : "border-slate-700 bg-slate-800 text-slate-300"
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      {target === "document" && (
        <label className="text-sm text-slate-300">
          Тип документа
          <select
            value={docType}
            onChange={(e) => setDocType(e.target.value)}
            className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-800 px-3 py-2.5 text-base md:text-sm text-slate-100"
          >
            {DOC_TYPES.map((t) => (
              <option key={t.value} value={t.value}>
                {t.label}
              </option>
            ))}
          </select>
        </label>
      )}

      {target === "assistant" && (
        <label className="text-sm text-slate-300">
          Поручение или вопрос (необязательно)
          <textarea
            rows={3}
            value={note}
            onChange={(e) => setNote(e.target.value)}
            placeholder={`Что сделать с этим (${agentName})?`}
            className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-800 px-3 py-2 text-base md:text-sm text-slate-100 placeholder-slate-400"
          />
        </label>
      )}

      {error && <p className="text-sm text-red-400">{error}</p>}

      <div className="mt-auto flex gap-3 pb-[env(safe-area-inset-bottom)]">
        <button
          type="button"
          onClick={() => router.replace("/documents")}
          className="min-h-11 flex-1 rounded-lg border border-slate-700 py-2.5 text-sm text-slate-300"
        >
          Отмена
        </button>
        <button
          type="button"
          onClick={() => void submit()}
          disabled={!canSubmit}
          className="min-h-11 flex-1 rounded-lg bg-sky-500 py-2.5 text-sm font-medium text-white disabled:opacity-60"
        >
          {busy
            ? "Отправка…"
            : target === "assistant"
              ? "Открыть чат"
              : target === "email"
                ? "Приложить"
                : "Загрузить"}
        </button>
      </div>
    </div>
  );
}
