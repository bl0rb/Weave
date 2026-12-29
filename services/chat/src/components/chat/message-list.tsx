'use client';

import { useLayoutEffect, useRef, type UIEvent } from 'react';
import { MessageBubble } from '@/components/chat/message-bubble';
import { useI18n } from '@/i18n/provider';
import type { UiMessage } from '@/lib/chat-types';
import type { MessageFeedback } from '@/types/weave-api';

const NEAR_BOTTOM_PX = 64;

interface MessageListProps {
  messages: UiMessage[];
  assistantName?: string;
  /** Called with the id of the answer whose guard banner was clicked. */
  onResetScopeAndRetry?: (assistantMessageId: string) => void;
  /** Sends a clarification option's ready-made follow-up as the next user
   * message -- see `MessageBubble`'s own prop of the same name. */
  onClarifyOption?: (message: string) => void;
  /** Follow-up chips of the latest answer -- see `MessageBubble`'s prop
   * of the same name. */
  onFollowUp?: (question: string) => void;
  selectedSourceMessageId: string | null;
  onSelectForSourcesPanel: (id: string) => void;
  /** The bot's `show_sources` — see `MessageBubble`'s prop of the same name. */
  showSources?: boolean;
  /** Records an answer's changed rating (by UI message id) — see
   * `MessageBubble`'s prop of the same name. */
  onFeedbackChange?: (messageId: string, feedback: MessageFeedback | null) => void;
}

export function MessageList({
  messages,
  assistantName,
  onResetScopeAndRetry,
  onClarifyOption,
  onFollowUp,
  selectedSourceMessageId,
  onSelectForSourcesPanel,
  showSources,
  onFeedbackChange,
}: MessageListProps) {
  const { t } = useI18n();
  const bottomRef = useRef<HTMLDivElement>(null);
  const nearBottomRef = useRef(true);
  const lastMessageIdRef = useRef<string | undefined>(undefined);
  const lastMessageId = messages.at(-1)?.id;
  const latestAnswerId = messages.findLast((message) => message.role !== 'user')?.id;

  useLayoutEffect(() => {
    const added = lastMessageIdRef.current !== lastMessageId;
    lastMessageIdRef.current = lastMessageId;
    if (added || nearBottomRef.current) bottomRef.current?.scrollIntoView({ block: 'end' });
  }, [messages, lastMessageId]);

  function handleScroll(event: UIEvent<HTMLDivElement>) {
    const { scrollHeight, scrollTop, clientHeight } = event.currentTarget;
    nearBottomRef.current = scrollHeight - scrollTop - clientHeight <= NEAR_BOTTOM_PX;
  }

  if (messages.length === 0) {
    return (
      <div className="flex flex-1 items-center justify-center text-sm text-[var(--muted)]">
        {t('chat.messageList.empty')}
      </div>
    );
  }

  return (
    // `role="log"` is the ARIA role built for exactly this: a
    // sequentially-appended transcript, implicitly `aria-live="polite"` —
    // announces a finished turn without re-reading the whole history on
    // every render (design target 5, "aria-live for new answers").
    <div className="chat-message-log flex flex-1 flex-col gap-3 overflow-y-auto px-4 pb-8 pt-4" role="log" onScroll={handleScroll} aria-label={t('chat.messageList.landmarkLabel')}>
      {messages.map((message) => (
        <MessageBubble
          key={message.id}
          message={message}
          assistantName={assistantName}
          onResetScopeAndRetry={onResetScopeAndRetry ? () => onResetScopeAndRetry(message.id) : undefined}
          onClarifyOption={onClarifyOption}
          isLatestAnswer={message.id === latestAnswerId}
          onFollowUp={onFollowUp}
          isSelectedForSourcesPanel={message.id === selectedSourceMessageId}
          onSelectForSourcesPanel={() => onSelectForSourcesPanel(message.id)}
          showSources={showSources}
          onFeedbackChange={onFeedbackChange ? (feedback) => onFeedbackChange(message.id, feedback) : undefined}
        />
      ))}
      <div ref={bottomRef} />
    </div>
  );
}
