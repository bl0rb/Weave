'use client';

import { Suspense } from 'react';
import { Gauge } from 'lucide-react';

import { AdminPageShell, PageHead, SectionPanel, SectionTabs, useBereich } from '@/components/admin/admin-page-shared';
import { GatesTab } from '@/components/admin/gates-tab';
import { useI18n } from '@/i18n/provider';

type Bereich = 'gates';

/**
 * Measurements of this installation with their thresholds; see docs/betrieb.md 13.1.
 */
export default function AdminBenchmarkPage() {
  return (
    <Suspense fallback={<main className="min-h-screen" />}>
      <AdminBenchmarkPageInner />
    </Suspense>
  );
}

function AdminBenchmarkPageInner() {
  const { t } = useI18n();
  const TABS: { id: Bereich; label: string; icon: typeof Gauge }[] = [
    { id: 'gates', label: t('admin.benchmark.tab.gates'), icon: Gauge },
  ];
  const [bereich, setBereich] = useBereich<Bereich>(TABS.map((tab) => tab.id), 'gates');
  return (
    <AdminPageShell>
      <PageHead title={t('admin.benchmark.pageTitle')} description={t('admin.benchmark.pageDescription')} />
      <SectionTabs idPrefix="benchmark" ariaLabel={t('admin.nav.section')} tabs={TABS} active={bereich} onChange={setBereich} />
      {bereich === 'gates' && (
        <SectionPanel idPrefix="benchmark" id="gates">
          <GatesTab />
        </SectionPanel>
      )}
    </AdminPageShell>
  );
}
