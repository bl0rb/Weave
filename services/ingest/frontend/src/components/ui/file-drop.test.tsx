// @vitest-environment jsdom
import { useState } from 'react';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it } from 'vitest';
import { FileDrop } from './file-drop';

afterEach(cleanup);

function Single() {
  const [file, setFile] = useState<File | null>(null);
  return <FileDrop label="Logo" accept=".svg,image/png" file={file} onClear={() => setFile(null)} onFiles={([picked]) => setFile(picked.file)} />;
}

it('takes the first accepted dropped file, reports the rest and can remove it', () => {
  render(<Single />);
  const zone = screen.getByText('Datei hierher ziehen').closest('.file-drop')!;
  const files = [new File(['x'], 'bild.bmp', { type: 'image/bmp' }), new File(['<svg/>'], 'logo.svg'), new File(['x'], 'zweites.svg')];
  fireEvent.drop(zone, { dataTransfer: { files, items: [], types: ['Files'] } });
  expect(screen.getByText('logo.svg')).toBeTruthy();
  expect(screen.getByText('1 Datei(en) in nicht unterstütztem Format übersprungen.')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'logo.svg entfernen' }));
  expect(screen.queryByText('logo.svg')).toBeNull();
});

it('names the hidden input by the field label and keeps the accept list', () => {
  render(<Single />);
  const input = screen.getByLabelText('Logo') as HTMLInputElement;
  expect(input.type).toBe('file');
  expect(input.accept).toBe('.svg,image/png');
  fireEvent.change(input, { target: { files: [new File(['x'], 'b.png', { type: 'image/png' })] } });
  expect(screen.getByText('b.png')).toBeTruthy();
});
