"use client";

import { WasmPluginsWorkbench } from "@/components/technology/WasmPluginsWorkbench";

export default function TechnologyPluginsPage() {
  return (
    <WasmPluginsWorkbench
      backHref="/technology"
      backLabel="К реестру техпроцессов"
    />
  );
}
