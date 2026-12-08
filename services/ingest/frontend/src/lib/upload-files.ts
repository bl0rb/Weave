/** File selection for uploads: files, whole folders (with subfolders) and drag & drop. */

/** What the knowledge portal processes, as an <input accept> list. */
export const UPLOAD_ACCEPT = ['.pdf', '.docx', '.pptx', '.xlsx', '.xls', '.png', '.jpg', '.jpeg', '.eml', '.md', '.xml', '.vtt'].join(',');

/** `path` is the file's place in a chosen or dropped folder ("Handbuch/Kapitel 1/a.pdf"), else its name. */
export type PickedFile = { file: File; path: string };

/** Whether a file fits an <input accept> list (".pdf", "image/*", "image/png"); an empty list takes all. */
export function matchesAccept(file: File, accept = ''): boolean {
  const tokens = accept.split(',').map(token => token.trim().toLowerCase()).filter(Boolean);
  if (!tokens.length) return true;
  const name = file.name.toLowerCase();
  const type = (file.type || '').toLowerCase();
  return tokens.some(token => token.startsWith('.') ? name.endsWith(token)
    : token.endsWith('/*') ? type.startsWith(token.slice(0, -1))
    : type === token);
}

// .DS_Store, macOS "._name.pdf" resource forks and anything inside .git and similar folders are
// never documents; they are dropped silently rather than reported as unsupported.
const isHidden = (path: string) => path.split('/').some(part => part.startsWith('.'));

/** Splits picked or dropped files into those the field takes and the number it does not. */
export function filterPicked(picked: PickedFile[], accept = ''): { accepted: PickedFile[]; rejected: number } {
  const visible = picked.filter(entry => !isHidden(entry.path));
  const accepted = visible.filter(entry => matchesAccept(entry.file, accept));
  return { accepted, rejected: visible.length - accepted.length };
}

/** Adds `added` to `current`, skipping files that are already selected. */
export function mergePicked(current: PickedFile[], added: PickedFile[]): PickedFile[] {
  const key = ({ file, path }: PickedFile) => `${path}\u0000${file.size}\u0000${file.lastModified}`;
  const seen = new Set(current.map(key));
  const files = [...current];
  for (const picked of added) {
    if (seen.has(key(picked))) continue;
    seen.add(key(picked));
    files.push(picked);
  }
  return files;
}

/** From an <input type="file">, with or without `webkitdirectory`. */
export function pickedFromList(list: FileList | readonly File[] | null): PickedFile[] {
  return Array.from(list ?? []).map(file => ({ file, path: file.webkitRelativePath || file.name }));
}

const readFile = (entry: FileSystemFileEntry) => new Promise<File>((resolve, reject) => entry.file(resolve, reject));
const readBatch = (reader: FileSystemDirectoryReader) => new Promise<FileSystemEntry[]>((resolve, reject) => reader.readEntries(resolve, reject));

async function walk(entry: FileSystemEntry, out: PickedFile[]): Promise<void> {
  const path = entry.fullPath.replace(/^\/+/, '') || entry.name;
  if (isHidden(path)) return;
  if (entry.isFile) { out.push({ file: await readFile(entry as FileSystemFileEntry), path }); return; }
  if (!entry.isDirectory) return;
  const reader = (entry as FileSystemDirectoryEntry).createReader();
  // readEntries hands out a directory in batches (100 in Chrome) until it returns an empty one.
  for (let batch = await readBatch(reader); batch.length; batch = await readBatch(reader)) {
    for (const child of batch) await walk(child, out);
  }
}

/** Dropped files and folders, folders read recursively. */
export async function pickedFromDrop(transfer: DataTransfer): Promise<PickedFile[]> {
  // The item list is only valid during the drop event: take every entry before the first await.
  const items = Array.from(transfer.items ?? []).filter(item => item.kind === 'file');
  const entries = items.map(item => item.webkitGetAsEntry?.() ?? null);
  if (!items.length || entries.some(entry => entry === null)) return pickedFromList(transfer.files);
  const out: PickedFile[] = [];
  for (const entry of entries) await walk(entry!, out);
  return out;
}
