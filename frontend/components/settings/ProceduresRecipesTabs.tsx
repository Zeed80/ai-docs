"use client";

import Link from "next/link";
import clsx from "clsx";

export function ProceduresRecipesTabs({
  active,
}: {
  active: "procedures" | "recipes";
}) {
  return (
    <div
      role="tablist"
      aria-label="Процедуры и рецепты агента"
      className="flex flex-wrap gap-1 border-b border-border pb-2"
    >
      <Link
        href="/settings/procedures"
        role="tab"
        aria-selected={active === "procedures"}
        className={clsx(
          "rounded-md px-3 py-1.5 text-sm font-medium transition-colors",
          active === "procedures"
            ? "bg-primary/15 text-primary"
            : "text-muted-foreground hover:bg-muted/50 hover:text-foreground",
        )}
      >
        Процедуры
      </Link>
      <Link
        href="/settings/recipes"
        role="tab"
        aria-selected={active === "recipes"}
        className={clsx(
          "rounded-md px-3 py-1.5 text-sm font-medium transition-colors",
          active === "recipes"
            ? "bg-primary/15 text-primary"
            : "text-muted-foreground hover:bg-muted/50 hover:text-foreground",
        )}
      >
        Рецепты
      </Link>
    </div>
  );
}
