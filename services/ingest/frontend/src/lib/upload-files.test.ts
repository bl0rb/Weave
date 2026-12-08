import { expect, it } from 'vitest';
import { filterPicked, matchesAccept, mergePicked, pickedFromDrop } from './upload-files';

const file = (name: string) => new File(['x'], name);
type Entry = { name: string; fullPath: string; isFile: boolean; isDirectory: boolean; file?: (ok: (f: File) => void) => void; createReader?: () => { readEntries: (ok: (e: Entry[]) => void) => void } };
const fileEntry = (path: string): Entry => ({ name: path.split('/').pop()!, fullPath: `/${path}`, isFile: true, isDirectory: false, file: ok => ok(file(path.split('/').pop()!)) });
// Hands out its children in batches of two, as readEntries does in larger batches in browsers.
const dirEntry = (path: string, children: Entry[]): Entry => ({ name: path.split('/').pop()!, fullPath: `/${path}`, isFile: false, isDirectory: true, createReader: () => {
  let offset = 0;
  return { readEntries: ok => { const batch = children.slice(offset, offset + 2); offset += 2; ok(batch); } };
} });

it('reads dropped folders with all subfolders and every batch of entries', async () => {
  const tree = dirEntry('Handbuch', [
    fileEntry('Handbuch/a.pdf'), fileEntry('Handbuch/b.md'), fileEntry('Handbuch/c.xml'),
    dirEntry('Handbuch/Kapitel 2', [fileEntry('Handbuch/Kapitel 2/d.docx'), dirEntry('Handbuch/Kapitel 2/Anhang', [fileEntry('Handbuch/Kapitel 2/Anhang/e.png')])]),
    dirEntry('Handbuch/.git', [fileEntry('Handbuch/.git/config.xml')]),
  ]);
  const transfer = { items: [{ kind: 'file', webkitGetAsEntry: () => tree }], files: [] } as unknown as DataTransfer;
  const picked = await pickedFromDrop(transfer);
  expect(picked.map(entry => entry.path)).toEqual(['Handbuch/a.pdf', 'Handbuch/b.md', 'Handbuch/c.xml', 'Handbuch/Kapitel 2/d.docx', 'Handbuch/Kapitel 2/Anhang/e.png']);
});

it('keeps only accepted formats, ignores hidden files without counting them, and dedupes', () => {
  const a = { file: file('a.PDF'), path: 'x/a.PDF' };
  const first = filterPicked([a, { file: file('b.exe'), path: 'x/b.exe' }, { file: file('._a.pdf'), path: 'x/._a.pdf' }], '.pdf,.md');
  expect(first).toEqual({ accepted: [a], rejected: 1 });
  expect(mergePicked([a], [a])).toEqual([a]);
});

it('matches accept lists by extension and MIME type', () => {
  expect(matchesAccept(new File(['x'], 'logo.SVG'), '.svg,image/png')).toBe(true);
  expect(matchesAccept(new File(['x'], 'bild', { type: 'image/png' }), '.svg,image/png')).toBe(true);
  expect(matchesAccept(new File(['x'], 'bild', { type: 'image/gif' }), 'image/*')).toBe(true);
  expect(matchesAccept(new File(['x'], 'logo.bmp', { type: 'image/bmp' }), '.svg,image/png')).toBe(false);
  expect(matchesAccept(new File(['x'], 'alles.bin'), '')).toBe(true);
});
