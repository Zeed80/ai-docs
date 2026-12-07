"use client";

import { useEffect, useState } from "react";
import QRCode from "qrcode";

export function QrCodeCanvas({
  value,
  size = 120,
  label,
}: {
  value: string;
  size?: number;
  label?: string;
}) {
  const [dataUrl, setDataUrl] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    QRCode.toDataURL(value, {
      width: size,
      margin: 1,
      color: { dark: "#0f172a", light: "#ffffff" },
    })
      .then((url) => {
        if (active) setDataUrl(url);
      })
      .catch(() => {
        if (active) setDataUrl(null);
      });
    return () => {
      active = false;
    };
  }, [value, size]);

  if (!dataUrl) {
    return (
      <div
        style={{ width: size, height: size }}
        className="rounded-lg bg-slate-800 border border-slate-700 flex items-center justify-center text-[10px] font-mono text-slate-400"
      >
        QR…
      </div>
    );
  }

  return (
    <div className="inline-flex flex-col items-center gap-1">
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img
        src={dataUrl}
        alt={label || `QR ${value}`}
        width={size}
        height={size}
        className="rounded-lg border border-slate-700 bg-white p-1"
      />
      {label && <span className="text-[10px] font-mono text-slate-400">{label}</span>}
    </div>
  );
}
