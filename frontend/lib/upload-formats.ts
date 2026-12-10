/**
 * Shared client-side file format catalog, smart type guessing, folder drop traversal,
 * SHA-256 pre-flight deduplication, and 90-degree image rotation for document uploads.
 *
 * Synchronized with backend/app/domain/file_types.py (DEFAULT_ALLOWED_EXTENSIONS).
 */

export const ALL_ALLOWED_EXTENSIONS: readonly string[] = [
  ".7z",
  ".bmp",
  ".brep",
  ".brp",
  ".bz2",
  ".cfg",
  ".cnc",
  ".csv",
  ".doc",
  ".docx",
  ".dwg",
  ".dxf",
  ".eml",
  ".fcstd",
  ".gcode",
  ".gif",
  ".glb",
  ".gltf",
  ".gz",
  ".htm",
  ".html",
  ".ifc",
  ".iges",
  ".igs",
  ".ini",
  ".iso",
  ".jpeg",
  ".jpg",
  ".json",
  ".log",
  ".md",
  ".mpf",
  ".msg",
  ".nc",
  ".obj",
  ".odp",
  ".ods",
  ".odt",
  ".parquet",
  ".pdf",
  ".ply",
  ".png",
  ".ppt",
  ".pptx",
  ".py",
  ".rar",
  ".rtf",
  ".sql",
  ".step",
  ".stl",
  ".stp",
  ".svg",
  ".tap",
  ".tar",
  ".tex",
  ".tgz",
  ".tif",
  ".tiff",
  ".toml",
  ".tsv",
  ".txt",
  ".webp",
  ".xls",
  ".xlsm",
  ".xlsx",
  ".xml",
  ".xz",
  ".yaml",
  ".yml",
  ".zip",
] as const;

export const ACCEPT_ALL_DOCUMENTS = ALL_ALLOWED_EXTENSIONS.join(",");

export const ACCEPT_DRAWING_FILES =
  ".dxf,.dwg,.pdf,.step,.stp,.iges,.igs,.svg,.ifc,.stl,.brep,.brp,.fcstd,.png,.jpg,.jpeg,.tif,.tiff,.bmp,.webp,.gif";

export const ACCEPT_CAD_SCAN_FILES =
  ".png,.jpg,.jpeg,.webp,.tif,.tiff,.bmp,.gif,.pdf";

const RASTER_IMAGE_EXTS = new Set([
  "png",
  "jpg",
  "jpeg",
  "tif",
  "tiff",
  "bmp",
  "webp",
  "gif",
]);

const VECTORIZABLE_EXTS = new Set([...RASTER_IMAGE_EXTS, "pdf"]);

const ARCHIVE_OR_EMAIL_EXTS = new Set([
  "zip",
  "7z",
  "rar",
  "tar",
  "tgz",
  "gz",
  "bz2",
  "xz",
  "eml",
  "msg",
]);

const TABULAR_SPEC_EXTS = new Set([
  "xlsx",
  "xls",
  "xlsm",
  "ods",
  "csv",
  "tsv",
]);

export function fileExtension(fileName: string): string {
  const dot = fileName.lastIndexOf(".");
  return dot >= 0 ? fileName.slice(dot + 1).toLowerCase() : "";
}

export function isRasterImageExt(fileName: string): boolean {
  return RASTER_IMAGE_EXTS.has(fileExtension(fileName));
}

export function isVectorizableDrawingExt(fileName: string): boolean {
  return VECTORIZABLE_EXTS.has(fileExtension(fileName));
}

export function isArchiveOrEmailExt(fileName: string): boolean {
  return ARCHIVE_OR_EMAIL_EXTS.has(fileExtension(fileName));
}

export function isTabularSpecExt(fileName: string): boolean {
  return TABULAR_SPEC_EXTS.has(fileExtension(fileName));
}

const EXT_TO_DOC_TYPE: Record<string, string> = {
  dwg: "drawing",
  dxf: "drawing",
  svg: "drawing",
  step: "drawing",
  stp: "drawing",
  iges: "drawing",
  igs: "drawing",
  ifc: "drawing",
  stl: "drawing",
  brep: "drawing",
  brp: "drawing",
  fcstd: "drawing",
  xlsx: "invoice",
  xls: "invoice",
  xlsm: "invoice",
  ods: "invoice",
  docx: "letter",
  doc: "letter",
  odt: "letter",
  rtf: "letter",
  eml: "letter",
  msg: "letter",
};

const ESKD_DESIGNATION_RE = /(?:^|[^A-Za-zА-ЯЁа-яё0-9])[А-ЯЁA-Z]{2,5}\.\d{4,6}\.\d{2,4}/i;

export interface SmartGuessResult {
  docType: string;
  source: "extension" | "filename" | null;
}

/** Instant client-side doc_type suggestion by extension and Russian industrial filename patterns. */
export function smartGuessDocType(fileName: string): SmartGuessResult {
  const ext = fileExtension(fileName);
  if (ext && EXT_TO_DOC_TYPE[ext]) {
    return { docType: EXT_TO_DOC_TYPE[ext], source: "extension" };
  }

  const base = fileName.replace(/\.[^.]+$/, "");
  if (
    ESKD_DESIGNATION_RE.test(base) ||
    /(?:^|[_\-\s])(чертеж|чертёж|сб|деталь|развертка|развёртка|drawing|blueprint)(?:$|[_\-\s\d])/i.test(
      base,
    )
  ) {
    return { docType: "drawing", source: "filename" };
  }
  if (
    /(?:^|[_\-\s])(счет|счёт|упд|счф|on_nschfdoppr|invoice|inv)(?:$|[_\-\s\d№#])/i.test(
      base,
    )
  ) {
    return { docType: "invoice", source: "filename" };
  }
  if (/(?:^|[_\-\s])(договор|контракт|доп[\._\-\s]*согл|contract)(?:$|[_\-\s\d№#])/i.test(base)) {
    return { docType: "contract", source: "filename" };
  }
  if (/(?:^|[_\-\s])(акт|кс-2|кс-3|act)(?:$|[_\-\s\d№#])/i.test(base)) {
    return { docType: "act", source: "filename" };
  }
  if (/(?:^|[_\-\s])(торг-12|ттн|накладн|waybill)(?:$|[_\-\s\d№#])/i.test(base)) {
    return { docType: "waybill", source: "filename" };
  }
  if (/(?:^|[_\-\s])(кп|коммерческ|offer|quote)(?:$|[_\-\s\d№#])/i.test(base)) {
    return { docType: "commercial_offer", source: "filename" };
  }
  if (/(?:^|[_\-\s])(каталог|прайс|catalog|price_?list)(?:$|[_\-\s\d])/i.test(base)) {
    return { docType: "supplier_catalog", source: "filename" };
  }

  return { docType: "", source: null };
}

/** Compute SHA-256 hex digest in the browser for instant in-batch duplicate detection. */
export async function computeFileSha256Hex(
  file: File,
  maxBytes = 64 * 1024 * 1024,
): Promise<string | null> {
  if (file.size <= 0 || file.size > maxBytes) return null;
  if (typeof crypto === "undefined" || !crypto.subtle) return null;
  try {
    const buf = await file.arrayBuffer();
    const digest = await crypto.subtle.digest("SHA-256", buf);
    const arr = new Uint8Array(digest);
    return Array.from(arr, (b) => b.toString(16).padStart(2, "0")).join("");
  } catch {
    return null;
  }
}

interface WebkitEntryLike {
  isFile: boolean;
  isDirectory: boolean;
  name: string;
  file?: (cb: (f: File) => void, err?: (e: unknown) => void) => void;
  createReader?: () => {
    readEntries: (
      cb: (entries: WebkitEntryLike[]) => void,
      err?: (e: unknown) => void,
    ) => void;
  };
}

async function readDirectoryRecursive(entry: WebkitEntryLike): Promise<File[]> {
  if (entry.isFile && entry.file) {
    return new Promise((resolve) => {
      entry.file!(
        (f) => resolve(f.name.startsWith(".") ? [] : [f]),
        () => resolve([]),
      );
    });
  }
  if (entry.isDirectory && entry.createReader) {
    const reader = entry.createReader();
    const allEntries: WebkitEntryLike[] = [];
    // readEntries returns chunks (typically <= 100 entries) until empty array
    while (true) {
      const batch = await new Promise<WebkitEntryLike[]>((resolve) => {
        reader.readEntries(
          (list) => resolve(list),
          () => resolve([]),
        );
      });
      if (!batch.length) break;
      allEntries.push(...batch);
      if (allEntries.length >= 500) break;
    }
    const nested = await Promise.all(allEntries.map(readDirectoryRecursive));
    return nested.flat();
  }
  return [];
}

/** Extract files from a DataTransfer, recursively traversing dropped folders via webkitGetAsEntry. */
export async function extractDroppedFilesFromDataTransfer(
  dt: DataTransfer,
): Promise<{ files: File[]; rootFolderName: string | null }> {
  const items = dt.items ? Array.from(dt.items) : [];
  const entries: WebkitEntryLike[] = [];
  for (const item of items) {
    const withEntry = item as unknown as {
      webkitGetAsEntry?: () => WebkitEntryLike | null;
    };
    const entry =
      typeof withEntry.webkitGetAsEntry === "function"
        ? withEntry.webkitGetAsEntry()
        : null;
    if (entry) entries.push(entry);
  }

  if (!entries.length) {
    return { files: Array.from(dt.files ?? []), rootFolderName: null };
  }

  const rootDir = entries.find((e) => e.isDirectory);
  const collected = (await Promise.all(entries.map(readDirectoryRecursive))).flat();
  if (!collected.length && dt.files?.length) {
    return { files: Array.from(dt.files), rootFolderName: rootDir?.name ?? null };
  }
  return { files: collected, rootFolderName: rootDir?.name ?? null };
}

/** Rotate a raster image File 90 degrees clockwise in-browser using HTML5 Canvas. */
export async function rotateImageFile90(file: File): Promise<File> {
  if (typeof document === "undefined" || typeof createImageBitmap === "undefined") {
    return file;
  }
  const bitmap = await createImageBitmap(file);
  try {
    const canvas = document.createElement("canvas");
    canvas.width = bitmap.height;
    canvas.height = bitmap.width;
    const ctx = canvas.getContext("2d");
    if (!ctx) return file;
    ctx.translate(canvas.width / 2, canvas.height / 2);
    ctx.rotate(Math.PI / 2);
    ctx.drawImage(bitmap, -bitmap.width / 2, -bitmap.height / 2);
    const outType =
      file.type === "image/jpeg" || file.type === "image/webp"
        ? file.type
        : "image/png";
    const blob = await new Promise<Blob | null>((resolve) =>
      canvas.toBlob((b) => resolve(b), outType, 0.94),
    );
    if (!blob) return file;
    return new File([blob], file.name, {
      type: outType,
      lastModified: Date.now(),
    });
  } finally {
    bitmap.close();
  }
}
