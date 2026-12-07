const DB_NAME = "ai-docs-offline";
const STORE = "upload-queue";
const DB_VERSION = 1;
const QUEUE_CHANGED_EVENT = "aidocs:offline-queue-changed";

export interface QueuedUpload {
  id: string;
  filename: string;
  mime: string;
  data: ArrayBuffer;
  queuedAt: number;
  origin?: string;
  source?: string;
  requestedDocType?: string;
}

export interface EnqueueOptions {
  source?: string;
  requestedDocType?: string;
}

function currentOrigin(): string {
  return typeof window !== "undefined" ? window.location.origin : "";
}

function notifyQueueChanged(): void {
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent(QUEUE_CHANGED_EVENT));
  }
}

export function subscribeOfflineQueue(cb: () => void): () => void {
  if (typeof window === "undefined") return () => {};
  window.addEventListener(QUEUE_CHANGED_EVENT, cb);
  return () => window.removeEventListener(QUEUE_CHANGED_EVENT, cb);
}

function openDb(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = () => {
      if (!req.result.objectStoreNames.contains(STORE)) {
        req.result.createObjectStore(STORE, { keyPath: "id" });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

function matchesCurrentOrigin(entry: QueuedUpload): boolean {
  const origin = currentOrigin();
  if (!origin || !entry.origin) return true;
  return entry.origin === origin;
}

export async function enqueueUpload(
  file: File,
  options?: EnqueueOptions,
): Promise<string> {
  const db = await openDb();
  const data = await file.arrayBuffer();
  const entry: QueuedUpload = {
    id: crypto.randomUUID(),
    filename: file.name,
    mime: file.type,
    data,
    queuedAt: Date.now(),
    origin: currentOrigin() || undefined,
    source: options?.source,
    requestedDocType: options?.requestedDocType,
  };
  await new Promise<void>((resolve, reject) => {
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).put(entry);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
  db.close();
  notifyQueueChanged();
  return entry.id;
}

export async function getQueuedUploads(): Promise<
  Omit<QueuedUpload, "data">[]
> {
  const db = await openDb();
  const items = await new Promise<QueuedUpload[]>((resolve, reject) => {
    const tx = db.transaction(STORE, "readonly");
    const req = tx.objectStore(STORE).getAll();
    req.onsuccess = () => resolve(req.result as QueuedUpload[]);
    req.onerror = () => reject(req.error);
  });
  db.close();
  return items
    .filter(matchesCurrentOrigin)
    .sort((a, b) => a.queuedAt - b.queuedAt)
    .map(({ data: _data, ...rest }) => rest);
}

export async function flushQueue(
  uploadFn: (entry: QueuedUpload) => Promise<void>,
): Promise<{ flushed: number; failed: number }> {
  const db = await openDb();
  const allItems = await new Promise<QueuedUpload[]>((resolve, reject) => {
    const tx = db.transaction(STORE, "readonly");
    const req = tx.objectStore(STORE).getAll();
    req.onsuccess = () => resolve(req.result as QueuedUpload[]);
    req.onerror = () => reject(req.error);
  });

  const items = allItems.filter(matchesCurrentOrigin);
  let flushed = 0;
  let failed = 0;

  for (const item of items) {
    try {
      await uploadFn(item);
      await new Promise<void>((resolve, reject) => {
        const tx = db.transaction(STORE, "readwrite");
        tx.objectStore(STORE).delete(item.id);
        tx.oncomplete = () => resolve();
        tx.onerror = () => reject(tx.error);
      });
      flushed++;
    } catch {
      failed++;
    }
  }

  db.close();
  notifyQueueChanged();
  return { flushed, failed };
}

export async function removeFromQueue(id: string): Promise<void> {
  const db = await openDb();
  await new Promise<void>((resolve, reject) => {
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).delete(id);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
  db.close();
  notifyQueueChanged();
}

export async function clearAllQueuedUploads(): Promise<void> {
  const db = await openDb();
  await new Promise<void>((resolve, reject) => {
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).clear();
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
  db.close();
  notifyQueueChanged();
}
