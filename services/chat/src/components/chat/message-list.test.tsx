// @vitest-environment jsdom
import { useLayoutEffect } from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MessageList } from '@/components/chat/message-list';
import { pendingAssistantMessage, userMessage, type UiMessage } from '@/lib/chat-types';

const scrollIntoView = vi.fn();

beforeEach(() => {
  scrollIntoView.mockReset();
  Element.prototype.scrollIntoView = scrollIntoView;
});
afterEach(() => cleanup());

const list = (messages: UiMessage[]) => (
  <MessageList messages={messages} selectedSourceMessageId={null} onSelectForSourcesPanel={() => {}} />
);

function scrollTo(scrollTop: number) {
  const log = screen.getByRole('log');
  Object.defineProperties(log, {
    scrollHeight: { configurable: true, value: 2000 },
    clientHeight: { configurable: true, value: 500 },
  });
  fireEvent.scroll(log, { target: { scrollTop } });
}

it('follows a growing answer only while the reader is at the end', () => {
  const question = userMessage('Frage');
  const answer = pendingAssistantMessage();
  const { rerender } = render(list([question, answer]));
  expect(scrollIntoView).toHaveBeenCalledTimes(1);

  rerender(list([question, { ...answer, content: 'Teil 1' }]));
  expect(scrollIntoView).toHaveBeenCalledTimes(2);

  scrollTo(300);
  rerender(list([question, { ...answer, content: 'Teil 1 und 2' }]));
  rerender(list([question, { ...answer, content: 'Teil 1 und 2', streaming: false }]));
  expect(scrollIntoView).toHaveBeenCalledTimes(2);

  scrollTo(1480);
  rerender(list([question, { ...answer, content: 'Teil 1, 2 und 3' }]));
  expect(scrollIntoView).toHaveBeenCalledTimes(3);
});

it('jumps to the end for a new message and for another conversation', () => {
  const messages = [userMessage('Frage'), pendingAssistantMessage()];
  const { rerender } = render(list(messages));
  scrollTo(300);

  rerender(list([...messages, userMessage('Nachfrage')]));
  expect(scrollIntoView).toHaveBeenCalledTimes(2);

  scrollTo(300);
  rerender(list([userMessage('Anderes Gespräch')]));
  expect(scrollIntoView).toHaveBeenCalledTimes(3);
});

it('keeps following when a queued scroll event meets the grown answer', () => {
  const question = userMessage('Frage');
  const answer = pendingAssistantMessage();
  function QueuedScroll({ content }: { content: string }) {
    useLayoutEffect(() => { screen.getByRole('log').dispatchEvent(new Event('scroll')); }, [content]);
    return null;
  }
  const view = (content: string) => <>{list([question, { ...answer, content }])}<QueuedScroll content={content} /></>;
  const { rerender } = render(view('Teil'));
  const log = screen.getByRole('log');
  Object.defineProperties(log, {
    scrollHeight: { configurable: true, get: () => 500 + log.textContent!.length },
    clientHeight: { configurable: true, value: 500 },
  });
  scrollIntoView.mockImplementation(() => { log.scrollTop = log.scrollHeight - 500; });

  rerender(view('Teil '.repeat(50)));
  rerender(view('Teil '.repeat(100)));
  expect(log.scrollTop).toBe(log.scrollHeight - 500);
});
