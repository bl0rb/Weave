'use client';

import { Suspense, useEffect } from 'react';
import { Bot, BrainCircuit, KeyRound, MessageSquareText, ScanEye } from 'lucide-react';

import {
  AdminPageShell,
  PageHead,
  SectionPanel,
  SectionTabs,
  useBereich,
} from '@/components/admin/admin-page-shared';
import { BotsTab } from '@/components/admin/bots-tab';
import { ChatEndpointsSection, ChatProviderTab } from '@/components/admin/chat-provider-tab';
import { KnowledgeMemoryTab } from '@/components/admin/knowledge-memory-tab';
import { LlmAccessTab } from '@/components/admin/llm-access-tab';
import { RetrievalProviderTab } from '@/components/admin/retrieval-provider-tab';
import { useI18n } from '@/i18n/provider';
import { useAuth } from '@/lib/auth-context';

type Bereich = 'bots' | 'chat-llm' | 'suche-modelle' | 'wissensgedaechtnis' | 'llm-zugaenge';

export default function AdminWissenPage() {
  return (
    <Suspense fallback={<main className="min-h-screen" />}>
      <AdminWissenPageInner />
    </Suspense>
  );
}

function AdminWissenPageInner() {
  const { t } = useI18n();
  const { user } = useAuth();
  const ALL_TABS: { id: Bereich; label: string; icon: typeof Bot }[] = [
    { id: 'bots', label: t('admin.knowledge.tab.bots'), icon: Bot },
    { id: 'chat-llm', label: t('admin.knowledge.tab.chatLlm'), icon: MessageSquareText },
    { id: 'suche-modelle', label: t('admin.knowledge.tab.searchModels'), icon: ScanEye },
    { id: 'wissensgedaechtnis', label: t('admin.knowledge.tab.memory'), icon: BrainCircuit },
    { id: 'llm-zugaenge', label: t('admin.knowledge.tab.llmAccess'), icon: KeyRound },
  ];
  // Bot admins manage bots only; the LLM and search settings stay with admins.
  const TABS = user?.role === 'admin' ? ALL_TABS : ALL_TABS.filter((tab) => tab.id === 'bots');
  const IDS = ALL_TABS.map((tab) => tab.id);
  const [selected, setBereich] = useBereich<Bereich>(IDS, 'bots');
  const bereich = TABS.some((tab) => tab.id === selected) ? selected : 'bots';
  const selectedHidden = bereich !== selected;
  // A bot admin on ?bereich=chat-llm sees the bots tab: correct the URL once
  // (useBereich's setter replaces, so Back is unaffected). Only once the user
  // is loaded, so an admin's deep link survives the auth round-trip.
  useEffect(() => {
    if (user && selectedHidden) setBereich('bots');
  }, [user, selectedHidden, setBereich]);

  return (
    <AdminPageShell allowBotAdmin>
      <PageHead title={t('admin.knowledge.pageTitle')} description={t('admin.knowledge.pageDescription')} />
      <SectionTabs idPrefix="wissen" ariaLabel={t('admin.nav.section')} tabs={TABS} active={bereich} onChange={setBereich} />
      {bereich === 'bots' && (
        <SectionPanel idPrefix="wissen" id="bots">
          <BotsTab />
        </SectionPanel>
      )}
      {bereich === 'chat-llm' && (
        <SectionPanel idPrefix="wissen" id="chat-llm">
          <ChatProviderTab />
          <ChatEndpointsSection />
        </SectionPanel>
      )}
      {bereich === 'suche-modelle' && (
        <SectionPanel idPrefix="wissen" id="suche-modelle">
          <RetrievalProviderTab />
        </SectionPanel>
      )}
      {bereich === 'wissensgedaechtnis' && (
        <SectionPanel idPrefix="wissen" id="wissensgedaechtnis">
          <KnowledgeMemoryTab />
        </SectionPanel>
      )}
      {bereich === 'llm-zugaenge' && (
        <SectionPanel idPrefix="wissen" id="llm-zugaenge">
          <LlmAccessTab />
        </SectionPanel>
      )}
    </AdminPageShell>
  );
}
