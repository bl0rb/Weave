'use client';

import { Suspense } from 'react';
import { DatabaseBackup, FileKey, Palette, RefreshCcw, ShieldCheck, SlidersHorizontal, Wrench } from 'lucide-react';

import {
  AdminPageShell,
  PageHead,
  SectionPanel,
  SectionTabs,
  useBereich,
} from '@/components/admin/admin-page-shared';
import { BackupTab } from '@/components/admin/backup-tab';
import { BrandingTab } from '@/components/admin/branding-tab';
import { ClientCertificatesTab } from '@/components/admin/client-certificates-tab';
import { ConfigTab } from '@/components/admin/config-tab';
import { ReingestTab } from '@/components/admin/reingest-tab';
import { TechnicalIdentitiesTab } from '@/components/admin/technical-identities-tab';
import { IndexMaintenanceSection } from '@/components/admin/retrieval-provider-tab';
import { useI18n } from '@/i18n/provider';

type Bereich = 'sicherung' | 'konfiguration' | 'identitaeten' | 'zertifikate' | 'werkzeuge' | 'neu-einlesen' | 'erscheinungsbild';

export default function AdminBetriebPage() {
  return (
    <Suspense fallback={<main className="min-h-screen" />}>
      <AdminBetriebPageInner />
    </Suspense>
  );
}

function AdminBetriebPageInner() {
  const { t } = useI18n();
  const TABS: { id: Bereich; label: string; icon: typeof DatabaseBackup }[] = [
    { id: 'sicherung', label: t('admin.operations.tab.backup'), icon: DatabaseBackup },
    { id: 'konfiguration', label: t('admin.operations.tab.config'), icon: SlidersHorizontal },
    { id: 'identitaeten', label: t('admin.operations.tab.identities'), icon: ShieldCheck },
    { id: 'zertifikate', label: t('admin.operations.tab.certificates'), icon: FileKey },
    { id: 'werkzeuge', label: t('admin.operations.tab.tools'), icon: Wrench },
    { id: 'neu-einlesen', label: t('admin.operations.tab.reingest'), icon: RefreshCcw },
    { id: 'erscheinungsbild', label: t('admin.operations.tab.branding'), icon: Palette },
  ];
  const IDS = TABS.map((tab) => tab.id);
  const [bereich, setBereich] = useBereich<Bereich>(IDS, 'sicherung');
  return (
    <AdminPageShell>
      <PageHead
        title={t('admin.operations.pageTitle')}
        description={t('admin.operations.pageDescription')}
      />
      <SectionTabs idPrefix="betrieb" ariaLabel={t('admin.nav.section')} tabs={TABS} active={bereich} onChange={setBereich} />
      {bereich === 'sicherung' && (
        <SectionPanel idPrefix="betrieb" id="sicherung">
          <BackupTab />
        </SectionPanel>
      )}
      {bereich === 'konfiguration' && (
        <SectionPanel idPrefix="betrieb" id="konfiguration">
          <ConfigTab />
        </SectionPanel>
      )}
      {bereich === 'identitaeten' && (
        <SectionPanel idPrefix="betrieb" id="identitaeten">
          <TechnicalIdentitiesTab />
        </SectionPanel>
      )}
      {bereich === 'zertifikate' && (
        <SectionPanel idPrefix="betrieb" id="zertifikate">
          <ClientCertificatesTab />
        </SectionPanel>
      )}
      {bereich === 'werkzeuge' && (
        <SectionPanel idPrefix="betrieb" id="werkzeuge">
          <IndexMaintenanceSection />
        </SectionPanel>
      )}
      {bereich === 'neu-einlesen' && (
        <SectionPanel idPrefix="betrieb" id="neu-einlesen">
          <ReingestTab />
        </SectionPanel>
      )}
      {bereich === 'erscheinungsbild' && (
        <SectionPanel idPrefix="betrieb" id="erscheinungsbild">
          <BrandingTab />
        </SectionPanel>
      )}
    </AdminPageShell>
  );
}
