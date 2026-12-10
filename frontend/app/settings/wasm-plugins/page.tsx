"use client";

import { WasmPluginsWorkbench } from "@/components/technology/WasmPluginsWorkbench";

export default function SettingsWasmPluginsPage() {
  return (
    <WasmPluginsWorkbench
      backHref="/settings"
      backLabel="К настройкам агента"
    />
  );
}
