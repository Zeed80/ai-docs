"use client";

import { createContext, useContext, useState, type ReactNode } from "react";

interface KeyboardState {
  showHelp: boolean;
  setShowHelp: (v: boolean) => void;
  showPalette: boolean;
  setShowPalette: (v: boolean) => void;
}

const KeyboardContext = createContext<KeyboardState>({
  showHelp: false,
  setShowHelp: () => {},
  showPalette: false,
  setShowPalette: () => {},
});

/**
 * Compatibility provider kept for root layout imports.
 * CommandPalette (Ctrl+K) and HelpModal (?) are now mounted inside ClientLayout
 * under AppearanceProvider, AuthProvider, and AgentNameProvider so there is only
 * a single instance of each dialog with full theme and user context.
 */
export function KeyboardProvider({ children }: { children: ReactNode }) {
  const [showHelp, setShowHelp] = useState(false);
  const [showPalette, setShowPalette] = useState(false);

  return (
    <KeyboardContext.Provider
      value={{ showHelp, setShowHelp, showPalette, setShowPalette }}
    >
      {children}
    </KeyboardContext.Provider>
  );
}

export function useKeyboard() {
  return useContext(KeyboardContext);
}
