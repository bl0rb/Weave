// @vitest-environment jsdom
// Origin and catalog links are only rendered for http(s) URLs; any
// other URL from the server (javascript:, data:) shows the label without a link.
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it } from 'vitest';
import type { PortalDocument, PortalSource } from '@/lib/portal';
import { SourceLabel, SourceOrigin } from './shared';

afterEach(cleanup);

const source = (url: string | null, path: string | null = null): PortalSource => ({ kind: 'confluence', label: 'Handbuch', path, url });
const doc = (src: PortalSource) => ({ source: src }) as PortalDocument;

it('links an http(s) origin', () => {
  render(<><SourceLabel source={source('https://wiki.example/pages/42')} /><SourceOrigin document={doc(source('https://wiki.example/pages/42'))} /></>);
  const links = screen.getAllByRole('link', { name: 'Handbuch' });
  expect(links.map(link => link.getAttribute('href'))).toEqual(['https://wiki.example/pages/42', 'https://wiki.example/pages/42']);
});

it.each(['javascript:alert(document.cookie)', 'data:text/html,<script>alert(1)</script>'])('renders %s as plain label', url => {
  const { container } = render(<><SourceLabel source={source(url)} /><SourceOrigin document={doc(source(url))} /></>);
  expect(container.querySelector('a')).toBeNull();
  expect(container.textContent).toBe('Handbuch · Handbuch');
});

it('keeps the folder path when the URL is refused', () => {
  const { container } = render(<SourceOrigin document={doc(source('javascript:alert(1)', 'Ordner/Unterordner'))} />);
  expect(container.querySelector('a')).toBeNull();
  expect(container.textContent).toBe(' · Handbuch: Ordner/Unterordner');
});
