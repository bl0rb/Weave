// @vitest-environment jsdom
// A document's external image is never loaded, not
// even on click; it is a link the viewer may open deliberately.
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it } from 'vitest';
import { MarkdownView } from './markdown-view';

afterEach(() => cleanup());

it('shows an external image as a link without referrer and never as an image', () => {
  const { container } = render(
    <MarkdownView markdown={'![Plan](https://cdn.example/plan.png?d=1) ![](https://other.example/x.gif)'} />,
  );
  expect(container.querySelector('img')).toBeNull();
  const link = screen.getByRole('link', { name: 'Plan' });
  expect(link.getAttribute('href')).toBe('https://cdn.example/plan.png?d=1');
  expect(link.getAttribute('rel')).toBe('noopener noreferrer');
  expect(screen.getByRole('link', { name: 'Externes Bild: other.example' })).toBeTruthy();
  expect(screen.queryByRole('button')).toBeNull();
});

// Dangerous schemes and raw HTML never reach the DOM
// as live links, images, scripts or event handlers.
const DANGEROUS_URLS = ['javascript:alert(1)', 'data:text/html,%3Cscript%3Ealert(1)%3C/script%3E', '//evil.example/x'];

it.each(DANGEROUS_URLS)('renders a link to %s as plain text without an href', (url) => {
  const { container } = render(<MarkdownView markdown={`[click me](${url})`} />);
  expect(screen.getByText('click me')).toBeTruthy();
  expect(container.querySelector('a[href]')).toBeNull();
  expect(container.innerHTML).not.toContain(url);
});

it.each(DANGEROUS_URLS)('never renders an image from %s', (url) => {
  const { container } = render(<MarkdownView markdown={`![pic](${url})`} />);
  expect(container.querySelector('img')).toBeNull();
  expect(container.querySelector('a[href]')).toBeNull();
  expect(container.innerHTML).not.toContain(url);
});

it.each(['<script>alert(1)</script>', '<img src=x onerror=alert(1)>'])('drops raw HTML %s', (html) => {
  const { container } = render(<MarkdownView markdown={`before\n\n${html}\n\nafter`} />);
  expect(container.querySelector('script')).toBeNull();
  expect(container.querySelector('img')).toBeNull();
  const handlers = Array.from(container.querySelectorAll('*')).filter(element =>
    Array.from(element.attributes).some(attribute => attribute.name.toLowerCase().startsWith('on')),
  );
  expect(handlers).toHaveLength(0);
});
