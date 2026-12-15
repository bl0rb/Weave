// @vitest-environment jsdom
//
// The sources panel's cards lead with the locator — the wiki page link for a
// Confluence source, else the page number(s) — with the rest kept secondary.
// See source-cards.test.tsx for why this file opts into jsdom per file.
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { SourcesPanel } from '@/components/chat/sources-panel';
import type { Source } from '@/types/weave-api';

function makeSource(overrides: Partial<Source>): Source {
  return {
    source: 'confluence',
    original_filename: 'Handbuch.pdf',
    page_start: 4,
    page_end: 4,
    document_version: 2,
    document_id: 'doc-1',
    chunk_id: 0,
    score: 0.87,
    score_kind: 'rerank',
    collection: 'handbuch',
    ...overrides,
  };
}

describe('SourcesPanel', () => {
  afterEach(() => cleanup());

  it('shows the page number of a document source and keeps the details in one muted line', () => {
    render(<SourcesPanel sources={[makeSource({})]} />);
    expect(screen.getByText('S. 4')).toBeTruthy();
    expect(screen.getByText('v2 · Collection: handbuch · Relevanz 87 %')).toBeTruthy();
    expect(screen.queryByRole('link')).toBeNull();
  });

  it('shows only release-artifact images, proxied, and never loads an external one', () => {
    const { container } = render(
      <SourcesPanel sources={[makeSource({ images: ['https://attacker.example/pixel.gif?d=x', '/api/v1/portal/releases/3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f/artifacts/a.png'] })]} />
    );
    expect([...container.querySelectorAll('img')].map((img) => img.getAttribute('src'))).toEqual(['/api/portal-artifacts/3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f/a.png']);
  });

  it('shows no image strip when every image is external', () => {
    const { container } = render(<SourcesPanel sources={[makeSource({ images: ['https://attacker.example/pixel.gif'] })]} />);
    expect(container.querySelector('img')).toBeNull();
    expect(screen.queryByText('Bilder aus den Quellen')).toBeNull();
  });

  it('drops an image the proxy cannot deliver instead of showing a broken one', () => {
    const image = '/api/v1/portal/releases/3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f/artifacts/a.png';
    const { container } = render(<SourcesPanel sources={[makeSource({ ref: 1, images: [image] })]} />);
    fireEvent.error(container.querySelector('img')!);
    expect(container.querySelector('img')).toBeNull();
    expect(screen.queryByText('Bilder aus den Quellen')).toBeNull();
  });

  it('shows the sources of an answer that cites none of them once per document, without images, as not cited', () => {
    const image = '/api/v1/portal/releases/3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f/artifacts/a.png';
    const { container } = render(
      <SourcesPanel
        sources={[
          makeSource({ document_id: 'eks', original_filename: 'aws-eks-faq.md', chunk_id: 1, uncited: true, images: [image] }),
          makeSource({ document_id: 'poc', original_filename: 'claude-desktop-poc.md', chunk_id: 2, uncited: true }),
          makeSource({ document_id: 'eks', original_filename: 'aws-eks-faq.md', chunk_id: 7, uncited: true }),
        ]}
      />
    );
    expect(screen.getAllByText('aws-eks-faq.md')).toHaveLength(1);
    expect(screen.getByText('claude-desktop-poc.md')).toBeTruthy();
    expect(screen.getByText('Die Antwort zitiert keine dieser Quellen, sie wurden nur durchsucht.')).toBeTruthy();
    expect(container.querySelector('img')).toBeNull();
  });

  it('marks the uncited sources among cited ones', () => {
    const { container } = render(
      <SourcesPanel sources={[makeSource({ ref: 1 }), makeSource({ document_id: 'tier', chunk_id: 2, collection: 'tier', uncited: true })]} />
    );
    expect([...container.querySelectorAll('.source-card')].map((card) => card.textContent?.includes('Durchsucht, nicht zitiert'))).toEqual([false, true]);
    expect(screen.queryByText('Die Antwort zitiert keine dieser Quellen, sie wurden nur durchsucht.')).toBeNull();
  });

  it('keeps two cited passages of one document apart, each with its number', () => {
    render(
      <SourcesPanel
        sources={[
          makeSource({ document_id: 'eks', original_filename: 'aws-eks-faq.md', chunk_id: 1, ref: 1 }),
          makeSource({ document_id: 'eks', original_filename: 'aws-eks-faq.md', chunk_id: 7, ref: 3 }),
        ]}
      />
    );
    expect(screen.getAllByText('aws-eks-faq.md')).toHaveLength(2);
    expect(screen.queryByText('Die Antwort zitiert keine dieser Quellen, sie wurden nur durchsucht.')).toBeNull();
  });

  it('numbers only the sources the answer cites', () => {
    const { container } = render(
      <SourcesPanel sources={[makeSource({ ref: 3 }), makeSource({ document_id: 'doc-2', ref: null })]} />
    );
    expect([...container.querySelectorAll('.source-ref')].map((badge) => badge.textContent)).toEqual(['3']);
  });

  it('shows the wiki page as an external link for a Confluence source', () => {
    render(<SourcesPanel sources={[makeSource({ page_start: null, page_end: null, source_kind: 'confluence', source_url: 'https://wiki.example/pages/42' })]} />);
    const link = screen.getByRole('link', { name: 'Wiki-Seite öffnen' });
    expect(link.getAttribute('href')).toBe('https://wiki.example/pages/42');
    expect(link.getAttribute('target')).toBe('_blank');
    expect(link.getAttribute('rel')).toBe('noopener noreferrer');
    expect(screen.queryByText(/^S\. /)).toBeNull();
  });

  it('shows neither a locator nor a link when there is no page and no URL, and skips a missing version', () => {
    render(<SourcesPanel sources={[makeSource({ page_start: null, page_end: null, document_version: null, source_kind: 'upload', collection: null })]} />);
    expect(screen.queryByRole('link')).toBeNull();
    expect(screen.queryByText(/^S\. /)).toBeNull();
    expect(screen.getByText('Collection: ohne Collection · Relevanz 87 %')).toBeTruthy();
  });

  it('shows the fetch date of an API record that has no link', () => {
    render(<SourcesPanel sources={[makeSource({ page_start: null, page_end: null, source: 'Serviceware Knowledge', source_kind: 'api', fetched_at: '2026-11-03T12:00:00Z' })]} />);
    expect(screen.queryByRole('link')).toBeNull();
    expect(screen.getByText('API-Quelle · abgerufen am 3.11.2026')).toBeTruthy();
  });

  it('marks a knowledge-space overview from the knowledge memory', () => {
    render(<SourcesPanel sources={[makeSource({ document_id: 'collection:personal', original_filename: 'Übersicht: Personal', page_start: null, page_end: null, memory_kind: 'collection' })]} />);
    expect(screen.getByText('Übersicht: Personal')).toBeTruthy();
    expect(screen.getByText('Bereichs-Übersicht')).toBeTruthy();
  });
});
