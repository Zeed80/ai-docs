"use client";

import { getApiBaseUrl } from "@/lib/api-base";
import { documents as docsApi } from "@/lib/api-client";
import { ForwardModal } from "@/components/documents/forward-modal";
import { ShareToChatModal } from "@/components/documents/share-to-chat-modal";
import { PdfViewer } from "@/components/review/pdf-viewer";
import { CommentThread } from "@/components/review/comment-thread";
import { shareOut } from "@/lib/native-bridge";
import { useTranslations } from "next-intl";
import { useParams, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { tz } from "@/lib/user-time";

const API = getApiBaseUrl();

interface HandoverItem {
  id: string;
  entity_type: string;
  entity_id: string;
  to_user: string;
  to_user_name?: string;
  comment?: string;
  status: string;
  created_at: string;
}

interface DocumentDetail {
  id: string;
  file_name: string;
  file_hash: string;
  file_size: number;
  mime_type: string;
  page_count: number | null;
  doc_type: string | null;
  doc_type_confidence: number | null;
  status: string;
  source_channel: string | null;
  // Ф6.3 — which letter this document arrived in, when it came by mail.
  source_email_id: string | null;
  created_at: string;
  updated_at: string;
  extractions: Array<{
    id: string;
    model_name: string;
    overall_confidence: number | null;
    fields: Array<{
      field_name: string;
      field_value: string | null;
      confidence: number | null;
      confidence_reason: string | null;
      human_corrected: boolean;
    }>;
    created_at: string;
  }>;
  links: Array<{
    id: string;
    linked_entity_type: string;
    linked_entity_id: string;
    link_type: string;
  }>;
}

export default function DocumentPage() {
  const params = useParams();
  const router = useRouter();
  const tDoc = useTranslations("document");
  const tActions = useTranslations("actions");
  const [doc, setDoc] = useState<DocumentDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [showRejectDialog, setShowRejectDialog] = useState(false);
  const [rejectReason, setRejectReason] = useState("");
  const [showForwardModal, setShowForwardModal] = useState(false);
  const [showShareModal, setShowShareModal] = useState(false);
  const [mobileTab, setMobileTab] = useState<"preview" | "meta">("preview");
  const [pendingHandover, setPendingHandover] = useState<HandoverItem | null>(
    null,
  );
  const [similarDocs, setSimilarDocs] = useState<
    Array<{
      id: string;
      score: number;
      entity_type: string;
      snippet?: string | null;
    }>
  >([]);

  useEffect(() => {
    if (!params.id) return;
    fetch(`${API}/api/documents/${params.id}`)
      .then((r) => {
        if (!r.ok) throw new Error("Not found");
        return r.json();
      })
      .then(setDoc)
      .catch(() => setDoc(null))
      .finally(() => setLoading(false));
  }, [params.id]);

  useEffect(() => {
    if (!params.id) return;
    fetch(`${API}/api/handovers/outbox`, { credentials: "include" })
      .then((r) => (r.ok ? r.json() : []))
      .then((items: HandoverItem[]) => {
        const match = items.find(
          (h) =>
            h.entity_id === params.id &&
            h.entity_type === "document" &&
            h.status === "pending",
        );
        setPendingHandover(match ?? null);
      })
      .catch(() => setPendingHandover(null));
  }, [params.id]);

  useEffect(() => {
    if (!params.id) return;
    fetch(`${API}/api/search/similar/document/${params.id}?limit=3`, {
      credentials: "include",
    })
      .then((r) => (r.ok ? r.json() : { results: [] }))
      .then((data) => setSimilarDocs(data.results ?? []))
      .catch(() => {});
  }, [params.id]);

  // Keyboard shortcuts
  useEffect(() => {
    function handleKeyDown(e: KeyboardEvent) {
      if (
        e.target instanceof HTMLInputElement ||
        e.target instanceof HTMLTextAreaElement
      )
        return;
      if (e.key === "Escape") router.push("/inbox");
    }
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [router]);

  if (loading) {
    return (
      <div className="flex items-center justify-center h-full text-slate-400">
        Loading...
      </div>
    );
  }

  if (!doc) {
    return (
      <div className="flex items-center justify-center h-full text-slate-400">
        Document not found
      </div>
    );
  }

  const latestExtraction = doc.extractions?.[0] ?? null;
  const isDecided = doc.status === "approved" || doc.status === "rejected";

  async function handleApprove() {
    if (!doc || saving || isDecided) return;
    setSaving(true);
    try {
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      await docsApi.update(doc.id, { status: "approved" } as any);
      router.push("/inbox");
    } catch {
      setSaving(false);
    }
  }

  async function handleReject() {
    if (!doc || saving || isDecided) return;
    setSaving(true);
    try {
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      await docsApi.update(doc.id, { status: "rejected", reject_reason: rejectReason || undefined } as any);
      setShowRejectDialog(false);
      router.push("/inbox");
    } catch {
      setSaving(false);
    }
  }

  return (
    <div className="p-3 sm:p-4 md:p-6 max-w-5xl mx-auto">
      {/* Header */}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between mb-4">
        <div className="min-w-0">
          <button
            onClick={() => router.push("/inbox")}
            className="text-sm text-slate-400 hover:text-slate-300 mb-1.5 inline-flex items-center gap-1"
          >
            &larr; Во входящие
          </button>
          <h1 className="text-lg sm:text-xl font-bold break-words">
            {doc.file_name}
          </h1>
          <div className="flex flex-wrap items-center gap-2 sm:gap-3 mt-1">
            <span
              className={`px-2 py-0.5 text-xs font-medium rounded-full ${
                doc.status === "needs_review"
                  ? "bg-amber-900/40 text-amber-300"
                  : doc.status === "approved"
                    ? "bg-green-900/40 text-green-300"
                    : doc.status === "rejected"
                      ? "bg-red-900/40 text-red-300"
                      : "bg-slate-700 text-slate-200"
              }`}
            >
              {tDoc(`status.${doc.status}`)}
            </span>
            {doc.doc_type && (
              <span className="text-xs sm:text-sm text-slate-400">
                {tDoc(`type.${doc.doc_type}`)}
              </span>
            )}
            <span className="text-xs sm:text-sm text-slate-400">
              {(doc.file_size / 1024).toFixed(0)} КБ
            </span>
          </div>
        </div>

        {/* Actions */}
        <div className="flex flex-wrap gap-2">
          {latestExtraction && (
            <button
              onClick={() => router.push(`/documents/${params.id}/review`)}
              className="min-h-9 px-3 py-1.5 text-xs sm:text-sm bg-blue-500 text-white rounded-md hover:bg-blue-600 font-medium"
            >
              {tActions("review") ?? "Проверить"}
            </button>
          )}
          <button
            onClick={handleApprove}
            disabled={saving || isDecided}
            className="min-h-9 px-3 py-1.5 text-xs sm:text-sm bg-green-600 text-white rounded-md hover:bg-green-500 disabled:opacity-50"
          >
            {tActions("approve")}
          </button>
          <button
            onClick={() => setShowRejectDialog(true)}
            disabled={saving || isDecided}
            className="min-h-9 px-3 py-1.5 text-xs sm:text-sm bg-red-600 text-white rounded-md hover:bg-red-500 disabled:opacity-50"
          >
            {tActions("reject")}
          </button>
          <button
            onClick={() => setShowForwardModal(true)}
            className="min-h-9 px-3 py-1.5 text-xs sm:text-sm bg-slate-700 text-slate-100 rounded-md hover:bg-slate-600"
          >
            Переслать →
          </button>
          <button
            onClick={() =>
              window.dispatchEvent(
                new CustomEvent("aidocs:ask", {
                  detail: {
                    text: `Проанализируй документ @документ:${doc.id} (${doc.file_name}): проверь ключевые поля, риски и связи.`,
                  },
                }),
              )
            }
            className="min-h-9 px-3 py-1.5 text-xs sm:text-sm bg-indigo-600 text-white rounded-md hover:bg-indigo-500 font-medium"
          >
            Спросить Свету
          </button>
          <button
            onClick={() => setShowShareModal(true)}
            className="min-h-9 px-3 py-1.5 text-xs sm:text-sm bg-slate-700 text-slate-200 rounded-md hover:bg-slate-600"
          >
            В чат →
          </button>
          <button
            type="button"
            onClick={() =>
              void shareOut({
                title: doc.file_name,
                url:
                  typeof window !== "undefined" ? window.location.href : undefined,
              })
            }
            className="min-h-9 px-3 py-1.5 text-xs sm:text-sm border border-slate-600 bg-slate-800 text-slate-200 rounded-md hover:bg-slate-700"
          >
            Поделиться
          </button>
        </div>
      </div>

      {/* Mobile tab switcher */}
      <div className="mb-3 grid grid-cols-2 gap-1 rounded-xl border border-slate-700 bg-slate-800/80 p-1 lg:hidden">
        <button
          type="button"
          onClick={() => setMobileTab("preview")}
          className={`min-h-10 rounded-lg text-xs font-medium transition-colors ${
            mobileTab === "preview"
              ? "bg-sky-600 text-white"
              : "text-slate-300 hover:text-white"
          }`}
        >
          Документ
        </button>
        <button
          type="button"
          onClick={() => setMobileTab("meta")}
          className={`min-h-10 rounded-lg text-xs font-medium transition-colors ${
            mobileTab === "meta"
              ? "bg-sky-600 text-white"
              : "text-slate-300 hover:text-white"
          }`}
        >
          Реквизиты и связи
        </button>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4 lg:gap-6 lg:h-[calc(100vh-180px)] lg:min-h-[600px]">
        {/* PDF Viewer */}
        <div
          className={`${
            mobileTab === "preview" ? "block" : "hidden lg:block"
          } lg:col-span-2 h-[calc(100dvh-16rem)] min-h-[420px] lg:h-full lg:min-h-0`}
        >
          <PdfViewer
            documentId={doc.id}
            mimeType={doc.mime_type}
            highlightedBbox={null}
            bboxes={{}}
            activeField={null}
          />
        </div>

        {/* Sidebar — metadata + extraction */}
        <div
          className={`${
            mobileTab === "meta" ? "block" : "hidden lg:block"
          } space-y-4 lg:h-full lg:min-h-0 lg:overflow-auto lg:pr-1`}
        >
          {/* Metadata */}
          <div className="bg-slate-900 border border-slate-700 rounded-lg p-4">
            <h3 className="text-sm font-semibold mb-3">Метаданные</h3>
            <dl className="space-y-2 text-sm">
              <div>
                <dt className="text-slate-400">Хэш файла</dt>
                <dd className="font-mono text-xs truncate">{doc.file_hash}</dd>
              </div>
              <div>
                <dt className="text-slate-400">Источник</dt>
                <dd>
                  {doc.source_channel === "email" && doc.source_email_id ? (
                    <a
                      href={`/email?message=${doc.source_email_id}`}
                      className="text-blue-400 hover:underline"
                    >
                      Пришёл письмом — открыть переписку
                    </a>
                  ) : (
                    (doc.source_channel ?? "—")
                  )}
                </dd>
              </div>
              <div>
                <dt className="text-slate-400">Создан</dt>
                <dd>{new Date(doc.created_at).toLocaleString("ru-RU", { timeZone: tz() })}</dd>
              </div>
              {doc.doc_type_confidence != null && (
                <div>
                  <dt className="text-slate-400">Уверенность типа</dt>
                  <dd>{(doc.doc_type_confidence * 100).toFixed(0)}%</dd>
                </div>
              )}
            </dl>
          </div>

          {/* Extraction fields */}
          {latestExtraction && (
            <div className="bg-slate-900 border border-slate-700 rounded-lg p-4">
              <div className="flex items-center justify-between mb-3">
                <h3 className="text-sm font-semibold">Extracted Fields</h3>
                {latestExtraction.overall_confidence != null && (
                  <span
                    className={`text-xs px-2 py-0.5 rounded-full ${
                      latestExtraction.overall_confidence > 0.8
                        ? "bg-green-900/40 text-green-300"
                        : latestExtraction.overall_confidence > 0.5
                          ? "bg-amber-900/40 text-amber-300"
                          : "bg-red-900/40 text-red-300"
                    }`}
                  >
                    {(latestExtraction.overall_confidence * 100).toFixed(0)}%
                  </span>
                )}
              </div>
              <dl className="space-y-2 text-sm">
                {latestExtraction.fields.map((f) => (
                  <div
                    key={f.field_name}
                    className={`${f.confidence != null && f.confidence < 0.6 ? "bg-amber-900/20 -mx-2 px-2 py-1 rounded" : ""}`}
                  >
                    <dt className="text-slate-400 flex items-center gap-1">
                      {f.field_name}
                      {f.human_corrected && (
                        <span className="text-xs text-blue-500">
                          (corrected)
                        </span>
                      )}
                    </dt>
                    <dd className="font-medium">
                      {f.field_value ?? "—"}
                      {f.confidence != null && (
                        <span className="text-xs text-slate-400 ml-1">
                          ({(f.confidence * 100).toFixed(0)}%)
                        </span>
                      )}
                    </dd>
                  </div>
                ))}
              </dl>
            </div>
          )}

          {/* Links */}
          {(doc.links?.length ?? 0) > 0 && (
            <div className="bg-slate-900 border border-slate-700 rounded-lg p-4">
              <h3 className="text-sm font-semibold mb-3">Связи</h3>
              <ul className="space-y-1.5 text-sm">
                {(doc.links ?? []).map((l) => {
                  const href =
                    l.linked_entity_type === "document"
                      ? `/documents/${l.linked_entity_id}`
                      : l.linked_entity_type === "invoice"
                        ? `/invoices/${l.linked_entity_id}`
                        : l.linked_entity_type === "supplier"
                          ? `/suppliers/${l.linked_entity_id}`
                          : l.linked_entity_type === "anomaly"
                            ? `/anomalies`
                            : null;
                  return (
                    <li key={l.id} className="text-slate-300 flex items-center justify-between gap-2">
                      <span className="text-xs text-slate-400">{l.link_type}</span>
                      {href ? (
                        <button
                          onClick={() => router.push(href)}
                          className="text-blue-400 hover:underline text-left truncate"
                        >
                          {l.linked_entity_type} #{l.linked_entity_id.slice(0, 8)}
                        </button>
                      ) : (
                        <span>
                          {l.linked_entity_type} {l.linked_entity_id.slice(0, 8)}...
                        </span>
                      )}
                    </li>
                  );
                })}
              </ul>
            </div>
          )}

          {/* Similar documents */}
          {similarDocs.length > 0 && (
            <div className="bg-slate-900 border border-slate-700 rounded-lg p-4">
              <h3 className="text-sm font-semibold mb-3">Похожие документы</h3>
              <ul className="space-y-2">
                {similarDocs.map((s) => (
                  <li key={s.id}>
                    <button
                      onClick={() => router.push(`/documents/${s.id}`)}
                      className="w-full text-left group"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-xs text-blue-400 group-hover:underline truncate">
                          {s.snippet ?? s.id.slice(0, 12) + "…"}
                        </span>
                        <span className="shrink-0 text-xs text-slate-400">
                          {(s.score * 100).toFixed(0)}%
                        </span>
                      </div>
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {/* Handover status */}
          {pendingHandover && (
            <div className="bg-slate-800 border border-slate-700 rounded-lg p-4">
              <h3 className="text-xs font-semibold text-slate-400 mb-2 uppercase tracking-wide">
                Передача
              </h3>
              <p className="text-sm text-slate-300">
                Передан:{" "}
                <span className="font-medium">
                  → {pendingHandover.to_user_name ?? pendingHandover.to_user}
                </span>
              </p>
              <p className="text-xs text-slate-400 mt-1">
                {new Date(pendingHandover.created_at).toLocaleString("ru-RU", { timeZone: tz() })}
              </p>
              {pendingHandover.comment && (
                <p className="text-xs text-slate-400 mt-1 italic">
                  {pendingHandover.comment}
                </p>
              )}
            </div>
          )}

          {/* Comment thread */}
          <CommentThread entityType="document" entityId={doc.id} />
        </div>
      </div>

      {/* Forward modal */}
      {showForwardModal && (
        <ForwardModal
          entityType="document"
          entityId={doc.id}
          onClose={() => setShowForwardModal(false)}
          onSuccess={() => {
            fetch(`${API}/api/handovers/outbox`, { credentials: "include" })
              .then((r) => (r.ok ? r.json() : []))
              .then((items: HandoverItem[]) => {
                const match = items.find(
                  (h) =>
                    h.entity_id === doc.id &&
                    h.entity_type === "document" &&
                    h.status === "pending",
                );
                setPendingHandover(match ?? null);
              })
              .catch(() => {});
          }}
        />
      )}

      {/* Share to chat modal */}
      {showShareModal && (
        <ShareToChatModal
          entityType="document"
          entityId={doc.id}
          entityTitle={doc.file_name}
          onClose={() => setShowShareModal(false)}
        />
      )}

      {/* Reject dialog */}
      {showRejectDialog && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50">
          <div className="w-96 max-w-full mx-4 rounded-lg bg-slate-900 p-6 shadow-xl">
            <h3 className="mb-3 text-sm font-semibold text-slate-100">
              Причина отклонения
            </h3>
            <textarea
              autoFocus
              value={rejectReason}
              onChange={(e) => setRejectReason(e.target.value)}
              placeholder="Укажите причину..."
              rows={3}
              className="w-full resize-none rounded border border-slate-700 bg-slate-800 p-2 text-sm text-slate-100 placeholder-slate-500 focus:outline-none focus:ring-2 focus:ring-red-400"
            />
            <div className="mt-3 flex justify-end gap-2">
              <button
                onClick={() => setShowRejectDialog(false)}
                className="rounded border border-slate-700 px-3 py-1.5 text-sm text-slate-300 hover:bg-slate-800"
              >
                Отмена
              </button>
              <button
                onClick={handleReject}
                disabled={saving}
                className="rounded bg-red-500 px-3 py-1.5 text-sm text-white hover:bg-red-600 disabled:opacity-50"
              >
                Отклонить
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
