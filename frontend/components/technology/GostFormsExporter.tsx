"use client";

import { useState } from "react";

interface Props {
  planId: string;
  productCode?: string | null;
  planScope?: string | null;
  version?: string;
  normcontrolStatus?: string;
}

const ALL_FORMS = [
  { id: "ТЛ", name: "ТЛ — Титульный лист", gost: "ГОСТ 3.1105-2011 ф. 1" },
  { id: "МК", name: "МК — Маршрутная карта", gost: "ГОСТ 3.1118-82 ф. 1" },
  { id: "ОК", name: "ОК — Операционные карты (резание / сборка / сварка)", gost: "ГОСТ 3.1404 / 3.1407 / 3.1705" },
  { id: "КК", name: "КК — Комплектовочная карта (для сборок)", gost: "ГОСТ 3.1123-84 ф. 7" },
  { id: "ВО", name: "ВО — Ведомость оснастки и инструмента", gost: "ГОСТ 3.1122-84" },
  { id: "ВМ", name: "ВМ — Ведомость основных и вспомогательных материалов", gost: "ГОСТ 3.1123-84" },
  { id: "КЭ", name: "КЭ — Карта эскизов", gost: "ГОСТ 3.1105-2011 ф. 6" },
  { id: "МСЛ", name: "МСЛ — Маршрутно-сопроводительный лист партии с QR", gost: "СТП / Цех" },
];

export default function GostFormsExporter({ planId, planScope }: Props) {
  const isAssembly = planScope === "assembly" || planScope === "welded_assembly" || planScope === "subassembly";
  const [selected, setSelected] = useState<string[]>(
    isAssembly
      ? ["ТЛ", "МК", "ОК", "КК", "ВО", "ВМ", "МСЛ"]
      : ["ТЛ", "МК", "ОК", "ВО", "ВМ", "КЭ", "МСЛ"],
  );
  const [previewOpen, setPreviewOpen] = useState(false);

  const toggleForm = (id: string) => {
    setSelected((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id],
    );
  };

  const formsParam = encodeURIComponent(selected.join(","));
  const pdfUrl = `/api/technology/process-plans/${planId}/export-estd?format=pdf&forms=${formsParam}`;
  const pdfInlineUrl = `${pdfUrl}&inline=true`;
  const xlsxUrl = `/api/technology/process-plans/${planId}/export-estd?format=xlsx&forms=${formsParam}`;

  return (
    <div className="space-y-4">
      <div className="bg-zinc-900 border border-white/10 rounded-xl p-4 space-y-4">
        <div>
          <h3 className="text-sm font-semibold text-white">
            Комплект технологической документации по ГОСТ ЕСТД
          </h3>
          <p className="text-xs text-zinc-400 mt-0.5">
            Все листы PDF оформляются с рамкой А4, полем подшивки 20 мм и основной надписью ГОСТ 3.1103-2011.
          </p>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
          {ALL_FORMS.map((f) => (
            <label
              key={f.id}
              className="flex items-start gap-2.5 p-2.5 rounded-lg bg-zinc-800/60 border border-white/5 hover:border-white/15 cursor-pointer"
            >
              <input
                type="checkbox"
                checked={selected.includes(f.id)}
                onChange={() => toggleForm(f.id)}
                className="mt-0.5 rounded"
              />
              <div className="min-w-0">
                <div className="text-xs font-medium text-zinc-100">{f.name}</div>
                <div className="text-[11px] font-mono text-zinc-400">{f.gost}</div>
              </div>
            </label>
          ))}
        </div>

        <div className="flex flex-wrap gap-2 pt-2 border-t border-white/10">
          <a
            href={pdfUrl}
            className="px-4 py-2 bg-emerald-600 hover:bg-emerald-500 text-white rounded-lg text-sm font-semibold transition-colors"
          >
            📄 Скачать комплект PDF (ГОСТ 3.1103)
          </a>
          <a
            href={xlsxUrl}
            className="px-4 py-2 bg-blue-600 hover:bg-blue-500 text-white rounded-lg text-sm font-medium transition-colors"
          >
            📊 Скачать книгу XLSX
          </a>
          <button
            type="button"
            onClick={() => setPreviewOpen((v) => !v)}
            className="px-4 py-2 bg-zinc-800 hover:bg-zinc-700 border border-white/10 text-zinc-200 rounded-lg text-sm"
          >
            {previewOpen ? "Скрыть предпросмотр" : "👁 Предпросмотр PDF в браузере"}
          </button>
        </div>
      </div>

      {previewOpen && (
        <div className="bg-zinc-900 border border-white/10 rounded-xl overflow-hidden">
          <iframe
            src={pdfInlineUrl}
            title="Предпросмотр комплекта ГОСТ ЕСТД"
            className="w-full h-[680px] bg-white"
          />
        </div>
      )}
    </div>
  );
}
