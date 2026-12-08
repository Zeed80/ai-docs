"use client";

import dynamic from "next/dynamic";
import { usePathname } from "next/navigation";
import { AuthProvider } from "@/lib/auth-context";
import { AgentNameProvider } from "@/lib/agent-name";
import { AppearanceProvider } from "@/lib/appearance";
import { AppQueryProvider } from "@/lib/query-provider";
import { Sidebar } from "@/components/ui/sidebar";
import { ResizableLayout } from "@/components/ui/resizable-layout";
import { CommandPalette } from "@/components/ui/command-palette";
import { HelpProvider } from "@/components/help/help-context";
import { HelpModal } from "@/components/help/help-modal";
import { SectionGuard } from "@/components/auth/section-guard";
import { useEffect, useState } from "react";

// A route that owns the whole viewport — the CAD editor most of all: a
// tiny embedded 3D viewport squeezed next to a chat panel is the opposite
// of what a person doing real geometry work needs. Matches /cad/<id>/editor
// exactly (not /cad or /cad/<id> — those keep the normal chrome; only the
// dedicated editor route goes full-screen).
const CHROMELESS_ROUTE = /^\/cad\/[^/]+\/editor(\/|$)/;

function isChromeless(pathname: string | null): boolean {
  return !!pathname && CHROMELESS_ROUTE.test(pathname);
}

// AssistantPanel uses durable HTTP polling, localStorage and client-only state.
// ssr: false eliminates hydration mismatches on disabled/placeholder attributes.
const AssistantPanel = dynamic(
  () =>
    import("@/components/chat/assistant-panel").then((m) => ({
      default: m.AssistantPanel,
    })),
  {
    ssr: false,
    loading: () => <div className="relative w-full h-full bg-[var(--shell-bg)]" />,
  },
);

function LayoutInner({ children }: { children: React.ReactNode }) {
  const [paletteOpen, setPaletteOpen] = useState(false);
  const pathname = usePathname();
  const chromeless = isChromeless(pathname);

  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPaletteOpen((v) => !v);
      }
      if (e.key === "Escape") setPaletteOpen(false);
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  // Auth/access control (SectionGuard) still applies — only the sidebar,
  // resizable split and chat panel are skipped. Command palette (Ctrl+K)
  // stays available everywhere, the editor included.
  if (chromeless) {
    return (
      <>
        <SectionGuard>{children}</SectionGuard>
        <CommandPalette
          open={paletteOpen}
          onClose={() => setPaletteOpen(false)}
        />
        <HelpModal />
      </>
    );
  }

  return (
    <>
      <ResizableLayout
        sidebar={<Sidebar />}
        chat={<AssistantPanel />}
        onOpenCommandPalette={() => setPaletteOpen(true)}
      >
        <SectionGuard>{children}</SectionGuard>
      </ResizableLayout>
      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
      />
      <HelpModal />
    </>
  );
}

export function ClientLayout({ children }: { children: React.ReactNode }) {
  return (
    <AppQueryProvider>
      <AppearanceProvider>
        <AuthProvider>
          <AgentNameProvider>
            <HelpProvider>
              <LayoutInner>{children}</LayoutInner>
            </HelpProvider>
          </AgentNameProvider>
        </AuthProvider>
      </AppearanceProvider>
    </AppQueryProvider>
  );
}
