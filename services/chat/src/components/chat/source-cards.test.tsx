// @vitest-environment jsdom
//
// Covers FINDING 2: `Source.collection` must reach the UI and render
// honestly, including the `null` case, instead of being silently omitted.
// See vitest.config.ts's own docstring for why this file opts into jsdom
// via a per-file pragma while the rest of the suite stays plain Node.
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { SourceCards } from '@/components/chat/source-cards';
import type { Source } from '@/types/weave-api';

function makeSource(overrides: Partial<Source>): Source {
  return {
    source: 'confluence',
    original_filename: 'Handbuch.pdf',
    page_start: 1,
    page_end: 1,
    document_version: 2,
    document_id: 'doc-1',
    chunk_id: 0,
    score: 0.87,
    score_kind: 'rerank',
    collection: 'handbuch',
    ...overrides,
  };
}

describe('SourceCards', () => {
  afterEach(() => cleanup());

  it('shows the collection slug when one is set', () => {
    render(<SourceCards sources={[makeSource({ collection: 'handbuch' })]} />);
    expect(screen.queryByText('Collection: handbuch')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Belege (1)' }));
    expect(screen.getByText('Collection: handbuch')).toBeTruthy();
  });

  it('renders an explicit "ohne Collection" label for a null collection, never omitting the field', () => {
    render(<SourceCards sources={[makeSource({ chunk_id: 1, collection: null })]} />);
    fireEvent.click(screen.getByRole('button', { name: 'Belege (1)' }));
    expect(screen.getByText('Collection: ohne Collection')).toBeTruthy();
  });

  it('renders a deduplicated image strip proxied through the portal-artifacts route', () => {
    const imageUrl = 'http://ingest.example/api/v1/portal/releases/3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f/artifacts/diagram.png';
    const { container } = render(
      <SourceCards
        sources={[
          makeSource({ chunk_id: 1, images: [imageUrl] }),
          makeSource({ chunk_id: 2, images: [imageUrl, 'https://attacker.example/pixel.gif?d=x'] }),
        ]}
      />
    );
    expect(screen.getByText('Bilder aus den Quellen')).toBeTruthy();
    const images = container.querySelectorAll('img');
    expect(images).toHaveLength(1);
    expect(images[0].getAttribute('src')).toBe('/api/portal-artifacts/3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f/diagram.png');
  });

  it('lists the sources of an answer that cites none of them as searched, once per document and without images', () => {
    const imageUrl = '/api/v1/portal/releases/3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f/artifacts/diagram.png';
    const { container } = render(
      <SourceCards
        sources={[
          makeSource({ document_id: 'eks', original_filename: 'aws-eks-faq.md', chunk_id: 1, uncited: true, images: [imageUrl] }),
          makeSource({ document_id: 'eks', original_filename: 'aws-eks-faq.md', chunk_id: 2, uncited: true }),
        ]}
      />
    );
    expect(container.querySelector('img')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Durchsuchte Quellen (1)' }));
    expect(screen.getAllByText('aws-eks-faq.md')).toHaveLength(1);
  });

  it('marks the uncited sources among cited ones and counts only the cited', () => {
    const image = (name: string) => `/api/v1/portal/releases/3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f/artifacts/${name}.png`;
    const { container } = render(
      <SourceCards
        sources={[
          makeSource({ ref: 1, images: [image('a')] }),
          makeSource({ document_id: 'tier', original_filename: 'Tier.pdf', chunk_id: 1, collection: 'tier', uncited: true, images: [image('b')] }),
          makeSource({ document_id: 'tier', original_filename: 'Tier.pdf', chunk_id: 2, collection: 'tier', uncited: true }),
        ]}
      />
    );
    expect(container.querySelectorAll('img')).toHaveLength(1);
    fireEvent.click(screen.getByRole('button', { name: 'Belege (1)' }));
    expect(screen.getAllByText('Tier.pdf')).toHaveLength(1);
    const cards = [...container.querySelectorAll('.source-card')];
    expect(cards.map((card) => card.textContent?.includes('Durchsucht, nicht zitiert'))).toEqual([false, true]);
  });

  it('leaves no empty strip behind when every image fails to load', () => {
    const imageUrl = '/api/v1/portal/releases/3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f/artifacts/diagram.png';
    const { container } = render(<SourceCards sources={[makeSource({ ref: 1, images: [imageUrl] })]} />);
    fireEvent.error(container.querySelector('img')!);
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('.mb-2')).toBeNull();
  });

  it('links a wiki source to its exact page and names the uploader of an upload', () => {
    render(<SourceCards sources={[
      makeSource({ chunk_id: 1, source_kind: 'confluence', source_url: 'https://wiki.example/pages/42' }),
      makeSource({ chunk_id: 2, source: '3f2a.pdf', source_kind: 'upload', uploaded_by: 'ada', uploaded_at: '2026-09-28T10:00:00+00:00' }),
      makeSource({ chunk_id: 3, source_kind: 'upload', source_url: 'javascript:alert(1)' }),
    ]} />);
    fireEvent.click(screen.getByRole('button', { name: 'Belege (3)' }));
    const link = screen.getByRole('link', { name: 'Wiki-Seite öffnen' });
    expect(link.getAttribute('href')).toBe('https://wiki.example/pages/42');
    expect(link.getAttribute('rel')).toBe('noopener noreferrer');
    expect(screen.getByText('Hochgeladen von ada am 28.9.2026')).toBeTruthy();
    // Never a link for anything but http(s); the internal file name is not shown either.
    expect(screen.getAllByRole('link')).toHaveLength(1);
    expect(screen.queryByText('Quelle: 3f2a.pdf')).toBeNull();
  });

  it('labels an API record without a link by its fetch date and links one with a link template', () => {
    render(<SourceCards sources={[
      makeSource({ chunk_id: 1, source: 'Serviceware Knowledge', source_kind: 'api', fetched_at: '2026-11-03T12:00:00Z' }),
      makeSource({ chunk_id: 2, source: 'Serviceware Knowledge', source_kind: 'api' }),
      makeSource({ chunk_id: 3, source: 'https://kb.example/text/7', source_kind: 'api', source_url: 'https://kb.example/text/7', fetched_at: '2026-11-04T12:00:00Z' }),
    ]} />);
    fireEvent.click(screen.getByRole('button', { name: 'Belege (3)' }));
    expect(screen.getByText('API-Quelle · abgerufen am 3.11.2026')).toBeTruthy();
    expect(screen.getByText('API-Quelle')).toBeTruthy();
    // The connection name is no reader-facing locator.
    expect(screen.queryByText('Quelle: Serviceware Knowledge')).toBeNull();
    // With a URL the generic link path applies, with the fetch date next to it.
    const link = screen.getByRole('link', { name: 'Quelle öffnen' });
    expect(link.getAttribute('href')).toBe('https://kb.example/text/7');
    expect(screen.getByText(/Abgerufen am 4\.11\.2026/)).toBeTruthy();
    expect(screen.getAllByRole('link')).toHaveLength(1);
  });

  it('renders no image strip when no source carries images', () => {
    render(<SourceCards sources={[makeSource({})]} />);
    expect(screen.queryByText('Bilder aus den Quellen')).toBeNull();
  });

  it('shows a rerank score as a rounded percentage', () => {
    render(<SourceCards sources={[makeSource({ score: 0.87, score_kind: 'rerank' })]} />);
    fireEvent.click(screen.getByRole('button', { name: 'Belege (1)' }));
    expect(screen.getByText(/Relevanz 87 %/)).toBeTruthy();
  });

  it('hides the score for an rrf (non-reranked) source', () => {
    render(<SourceCards sources={[makeSource({ score: 0.02, score_kind: 'rrf' })]} />);
    fireEvent.click(screen.getByRole('button', { name: 'Belege (1)' }));
    expect(screen.queryByText(/Relevanz/)).toBeNull();
  });

  it('marks knowledge-memory sources and drops the page locator for them', () => {
    render(<SourceCards sources={[
      makeSource({ document_id: 'collection:personal', chunk_id: 0, original_filename: 'Übersicht: Personal', document_version: null, page_start: null, page_end: null, memory_kind: 'collection' }),
      makeSource({ document_id: 'doc-2', chunk_id: 0, page_start: null, page_end: null, memory_kind: 'document' }),
      makeSource({ document_id: 'doc-3', chunk_id: 4 }),
    ]} />);
    fireEvent.click(screen.getByRole('button', { name: 'Belege (3)' }));
    expect(screen.getByText('Bereichs-Übersicht')).toBeTruthy();
    expect(screen.getByText('Zusammenfassung')).toBeTruthy();
    expect(screen.getAllByText(/S\. 1/)).toHaveLength(1);  // only the ordinary chunk keeps its page
  });
});
