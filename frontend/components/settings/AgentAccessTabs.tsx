"use client";

import Link from "next/link";
import clsx from "clsx";

export function AgentAccessTabs({
  active,
}: {
  active: "browser" | "delegations";
}) {
  return (
    <div
      role="tablist"
      aria-label="Доступы агенту"
      className="flex flex-wrap gap-1 border-b border-border pb-2"
    >
      <Link
        href="/settings/browser"
        role="tab"
        aria-selected={active === "browser"}
        className={clsx(
          "rounded-md px-3 py-1.5 text-sm font-medium transition-colors",
          active === "browser"
            ? "bg-primary/15 text-primary"
            : "text-muted-foreground hover:bg-muted/50 hover:text-foreground",
        )}
      >
        Пароли и профиль браузера
      </Link>
      <Link
        href="/settings/delegations"
        role="tab"
        aria-selected={active === "delegations"}
        className={clsx(
          "rounded-md px-3 py-1.5 text-sm font-medium transition-colors",
          active === "delegations"
            ? "bg-primary/15 text-primary"
            : "text-muted-foreground hover:bg-muted/50 hover:text-foreground",
        )}
      >
        Ограниченные разрешения
      </Link>
    </div>
  );
}
