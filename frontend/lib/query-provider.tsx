"use client";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useState, type ReactNode } from "react";

export const DEFAULT_QUERY_OPTIONS = {
  queries: {
    staleTime: 15_000,
    refetchOnWindowFocus: true,
    refetchIntervalInBackground: false,
    retry: 1,
  },
} as const;

export function AppQueryProvider({ children }: { children: ReactNode }) {
  const [queryClient] = useState(
    () =>
      new QueryClient({
        defaultOptions: DEFAULT_QUERY_OPTIONS,
      }),
  );

  return (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
}
