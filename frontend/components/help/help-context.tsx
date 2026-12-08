"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";

export type HelpModalTab = "context" | "catalog" | "shortcuts";

export interface OpenHelpOptions {
  tab?: HelpModalTab;
  articleId?: string | null;
}

export interface HelpContextValue {
  open: boolean;
  tab: HelpModalTab;
  articleId: string | null;
  openHelp: (opts?: OpenHelpOptions) => void;
  openContextualHelp: () => void;
  closeHelp: () => void;
  setTab: (tab: HelpModalTab) => void;
  setArticleId: (id: string | null) => void;
}

const HelpContext = createContext<HelpContextValue>({
  open: false,
  tab: "context",
  articleId: null,
  openHelp: () => {},
  openContextualHelp: () => {},
  closeHelp: () => {},
  setTab: () => {},
  setArticleId: () => {},
});

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (target.isContentEditable) return true;
  return Boolean(target.closest("[contenteditable='true']"));
}

export function HelpProvider({ children }: { children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const [tab, setTab] = useState<HelpModalTab>("context");
  const [articleId, setArticleId] = useState<string | null>(null);

  const openHelp = useCallback((opts?: OpenHelpOptions) => {
    if (opts?.articleId) {
      setArticleId(opts.articleId);
      setTab(opts.tab ?? "catalog");
    } else {
      setTab(opts?.tab ?? "context");
      if (opts?.articleId === null) setArticleId(null);
    }
    setOpen(true);
  }, []);

  const openContextualHelp = useCallback(() => {
    setTab("context");
    setOpen(true);
  }, []);

  const closeHelp = useCallback(() => {
    setOpen(false);
  }, []);

  useEffect(() => {
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape" && open) {
        e.preventDefault();
        setOpen(false);
        return;
      }
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      if (isEditableTarget(e.target)) return;

      if (e.key === "?") {
        e.preventDefault();
        setOpen((prev) => {
          if (!prev) setTab("context");
          return !prev;
        });
      }
    }

    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [open]);

  const value = useMemo<HelpContextValue>(
    () => ({
      open,
      tab,
      articleId,
      openHelp,
      openContextualHelp,
      closeHelp,
      setTab,
      setArticleId,
    }),
    [open, tab, articleId, openHelp, openContextualHelp, closeHelp],
  );

  return <HelpContext.Provider value={value}>{children}</HelpContext.Provider>;
}

export function useHelp(): HelpContextValue {
  return useContext(HelpContext);
}
