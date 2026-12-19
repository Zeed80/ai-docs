"use client";

export interface CadPaletteCommand {
  id: string;
  label: string;
  shortcut?: string;
  description?: string;
  run: () => void;
}

let activeCommands: CadPaletteCommand[] = [];
const listeners = new Set<() => void>();

export function setCadCommands(commands: CadPaletteCommand[]) {
  activeCommands = commands;
  listeners.forEach((cb) => cb());
}

export function getCadCommands(): CadPaletteCommand[] {
  return activeCommands;
}

export function subscribeCadCommands(cb: () => void): () => void {
  listeners.add(cb);
  return () => {
    listeners.delete(cb);
  };
}
