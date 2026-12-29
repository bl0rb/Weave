'use client';

import { useState, type FormEvent } from 'react';
import { Check, ChevronDown, ChevronRight, Copy, KeyRound, Library, LockKeyhole, Plus, RefreshCw, Search, ShieldCheck, ShieldOff } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { apiJson } from '@/lib/api';
import type { KnowledgeSpace } from '@/lib/portal';
import {
  Badge,
  ConfirmDialog,
  ErrorNotice,
  Field,
  LoadingState,
  Modal,
  SectionCard,
  apiSend,
  errorMessage,
  inputClass,
  useAdminList,
} from './admin-shared';
import type { ManagedBot } from './bots-tab';
import { CLIENT_CERTIFICATES_PATH, shortFingerprint, type ClientCertificate } from './client-certificates-tab';
import { SearchDialog, SearchSettingsInfo, type SearchSettings } from './technical-identity-search-dialog';
import { useI18n } from '@/i18n/provider';
import type { MessageKey, MessageVars } from '@/i18n/messages';

type TechnicalIdentity = SearchSettings & {
  id: string;
  name: string;
  description: string | null;
  allowed_collections: string[];
  // Optional: an Ingest before migration 0081 does not send them (= search only, no bots).
  scopes?: Scope[];
  allowed_bots?: string[];
  enabled: boolean;
  token_prefix: string;
  created_at: string;
  updated_at: string;
  last_used_at: string | null;
  expires_at: string | null;
  revoked_at: string | null;
  created_by: string | null;
  // Optional: an Ingest before migration 0075 does not send them (= bearer).
  auth_mode?: AuthMode;
  client_certificate_id?: string | null;
  client_certificate?: { id: string; name: string; fingerprint_sha256: string; not_after: string } | null;
};

export type AuthMode = 'bearer' | 'mtls' | 'bearer_mtls';
const AUTH_MODES: AuthMode[] = ['bearer', 'mtls', 'bearer_mtls'];

type Scope = 'search' | 'chat' | 'documents:read' | 'documents:write' | 'benchmark';
const SCOPES: Scope[] = ['search', 'chat', 'documents:read', 'documents:write', 'benchmark'];
const DEFAULT_SCOPES: Scope[] = ['search'];

type BotOption = Pick<ManagedBot, 'id'> & { name?: string };
/** The bot list is only needed to grant bots, so its state stays out of the tab's own loading and error state. */
type BotList = { items: BotOption[]; loading: boolean; error: string | null };

type TechnicalIdentityCreateResponse = TechnicalIdentity & { token: string };

const AUDIT_LIMIT = 200;
const AUDIT_EVENTS = ['all', 'administration', 'denied'] as const;
type AuditEvents = (typeof AUDIT_EVENTS)[number];
type AuditEntry = { id: string; event: string; actor: string | null; details: Record<string, unknown>; created_at: string };

const BASE_PATH = '/api/v1/auth/admin/technical-identities';

/**
 * Kept as a module-level function (not nested in the component) so its
 * `Date.now()` read isn't flagged as an impure call during render by
 * react-hooks/purity -- `t` is threaded in explicitly instead of closing
 * over it.
 */
function statusOf(item: TechnicalIdentity, t: (key: MessageKey, vars?: MessageVars) => string): { label: string; tone: 'emerald' | 'slate' | 'amber' } {
  if (item.revoked_at) return { label: t('admin.identities.status.revoked'), tone: 'slate' };
  if (item.expires_at && new Date(item.expires_at).getTime() <= Date.now()) return { label: t('admin.identities.status.expired'), tone: 'amber' };
  if (!item.enabled) return { label: t('admin.identities.status.disabled'), tone: 'slate' };
  return { label: t('admin.identities.status.active'), tone: 'emerald' };
}

export function TechnicalIdentitiesTab() {
  const { t, formatDate } = useI18n();
  const identities = useAdminList<TechnicalIdentity>(BASE_PATH);
  const spaces = useAdminList<KnowledgeSpace>('/api/v1/collections');
  const certificates = useAdminList<ClientCertificate>(CLIENT_CERTIFICATES_PATH);
  // Includes Runtime's YAML bots. May fail or take long without blocking the tab.
  const bots = useAdminList<ManagedBot>('/api/v1/auth/admin/bots');
  const [creating, setCreating] = useState(false);
  const [editingSpaces, setEditingSpaces] = useState<TechnicalIdentity | null>(null);
  const [editingPermissions, setEditingPermissions] = useState<TechnicalIdentity | null>(null);
  const [editingSearch, setEditingSearch] = useState<TechnicalIdentity | null>(null);
  const [editingAuth, setEditingAuth] = useState<TechnicalIdentity | null>(null);
  const [revoking, setRevoking] = useState<TechnicalIdentity | null>(null);
  const [rotating, setRotating] = useState<TechnicalIdentity | null>(null);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [issuedToken, setIssuedToken] = useState<TechnicalIdentityCreateResponse | null>(null);
  const [notice, setNotice] = useState('');
  const [actionError, setActionError] = useState<string | null>(null);

  const loading = identities.loading || spaces.loading || certificates.loading;
  const error = identities.error || spaces.error || certificates.error;

  function fmtDate(value: string | null): string {
    return value ? formatDate(value, { dateStyle: 'medium', timeStyle: 'short' }) : '–';
  }

  async function rotate(item: TechnicalIdentity) {
    setActionError(null);
    try {
      const rotated = await apiJson<TechnicalIdentityCreateResponse>(`${BASE_PATH}/${encodeURIComponent(item.id)}/rotate`, {
        method: 'POST',
      });
      setIssuedToken(rotated);
      setNotice('');
      await identities.reload();
    } catch (err) {
      setActionError(errorMessage(err));
    }
  }

  return <div className="space-y-6">
    <SectionCard
      title={t('admin.identities.title')}
      description={t('admin.identities.description')}
      actions={<Button variant="outline" size="sm" onClick={() => { setCreating(true); setNotice(''); }}><Plus size={15} />{t('admin.identities.create')}</Button>}
    >
      <ErrorNotice message={error} />
      <ErrorNotice message={actionError} />
      {notice && <p role="status" className="mb-4 rounded-xl bg-emerald-50 px-4 py-3 text-sm text-emerald-800">{notice}</p>}
      {loading ? <LoadingState label={t('admin.identities.loading')} /> : identities.items.length === 0 ? (
        <div className="flex flex-col items-center gap-3 py-10 text-center">
          <KeyRound className="h-9 w-9 text-slate-300" />
          <div><p className="font-medium text-slate-800">{t('admin.identities.emptyTitle')}</p><p className="mt-1 text-sm text-slate-500">{t('admin.identities.emptyBody')}</p></div>
          <Button variant="outline" size="sm" onClick={() => setCreating(true)}><Plus size={15} />{t('admin.identities.createFirst')}</Button>
        </div>
      ) : <ul className="divide-y divide-slate-100">
        {identities.items.map(item => {
          const status = statusOf(item, t);
          const isExpanded = expanded === item.id;
          const scopes = item.scopes ?? DEFAULT_SCOPES;
          const allowedBots = item.allowed_bots ?? [];
          const botNames = allowedBots.map(id => bots.items.find(bot => bot.id === id)?.name ?? id).join(', ');
          return <li key={item.id} className="py-4">
            <div className="flex flex-wrap items-start justify-between gap-4">
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                  <KeyRound size={18} className="text-emerald-700" />
                  <h3 className="font-semibold text-slate-950">{item.name}</h3>
                  <Badge tone={status.tone}>{status.label}</Badge>
                  <code className="rounded bg-slate-100 px-1.5 py-0.5 text-xs text-slate-500">{item.token_prefix}…</code>
                  <Badge tone="slate">{t(`admin.identities.authMode.${item.auth_mode ?? 'bearer'}`)}</Badge>
                </div>
                {item.description && <p className="mt-1 text-sm text-slate-600">{item.description}</p>}
                <div className="mt-2 flex flex-wrap gap-x-5 gap-y-1 text-xs text-slate-500">
                  <span>{t('admin.identities.knowledgeSpaces', { list: item.allowed_collections.length ? item.allowed_collections.join(', ') : t('admin.identities.none') })}</span>
                  <span>{t('admin.identities.scopesInfo', { list: scopes.length ? scopes.map(scope => t(`admin.identities.scope.${scope}`)).join(', ') : t('admin.identities.none') })}</span>
                  {scopes.includes('chat') ? <span>{t('admin.identities.botsInfo', { list: botNames || t('admin.identities.none') })}</span>
                    : botNames && <span>{t('admin.identities.botsInfoInactive', { list: botNames })}</span>}
                  <SearchSettingsInfo identity={item} />
                  <span>{t('admin.identities.lastUsed', { date: fmtDate(item.last_used_at) })}</span>
                  {item.expires_at && <span>{t('admin.identities.expiresAt', { date: fmtDate(item.expires_at) })}</span>}
                  {item.client_certificate && <span>{t('admin.identities.certificateInfo', { name: item.client_certificate.name })}</span>}
                </div>
              </div>
              <div className="flex flex-wrap gap-1">
                {!item.revoked_at && <Button variant="ghost" size="sm" onClick={() => setEditingSpaces(item)} aria-label={t('admin.identities.spacesEditAria', { name: item.name })}><Library size={15} />{t('admin.identities.knowledgeSpacesLegend')}</Button>}
                {!item.revoked_at && <Button variant="ghost" size="sm" onClick={() => setEditingPermissions(item)} aria-label={t('admin.identities.permissionsEditAria', { name: item.name })}><ShieldCheck size={15} />{t('admin.identities.permissionsEdit')}</Button>}
                {/* An Ingest before migration 0083 sends no search_defaults and would drop the settings silently. */}
                {!item.revoked_at && item.search_defaults && <Button variant="ghost" size="sm" onClick={() => setEditingSearch(item)} aria-label={t('admin.identities.search.editAria', { name: item.name })}><Search size={15} />{t('admin.identities.search.edit')}</Button>}
                <Button variant="ghost" size="sm" onClick={() => setEditingAuth(item)} aria-label={t('admin.identities.authEditAria', { name: item.name })}><LockKeyhole size={15} />{t('admin.identities.authEdit')}</Button>
                <Button variant="ghost" size="sm" onClick={() => setRotating(item)} aria-label={t('admin.identities.rotateAria', { name: item.name })}><RefreshCw size={15} />{t('admin.identities.rotate')}</Button>
                {!item.revoked_at && <Button variant="ghost" size="sm" onClick={() => setRevoking(item)} aria-label={t('admin.identities.revokeAria', { name: item.name })}><ShieldOff size={15} />{t('admin.identities.revoke')}</Button>}
                <Button variant="ghost" size="sm" onClick={() => setExpanded(isExpanded ? null : item.id)} aria-label={isExpanded ? t('admin.identities.auditCollapseAria', { name: item.name }) : t('admin.identities.auditExpandAria', { name: item.name })}>
                  {isExpanded ? <ChevronDown size={15} /> : <ChevronRight size={15} />}{t('admin.identities.audit')}
                </Button>
              </div>
            </div>
            {isExpanded && <AuditList identityId={item.id} />}
          </li>;
        })}
      </ul>}
    </SectionCard>

    {creating && <CreateDialog
      spaces={spaces.items}
      bots={bots}
      certificates={certificates.items}
      onClose={() => setCreating(false)}
      onCreated={async created => {
        setCreating(false);
        setIssuedToken(created);
        await identities.reload();
      }}
    />}

    {editingSpaces && <SpacesDialog
      identity={editingSpaces}
      spaces={spaces.items}
      onClose={() => setEditingSpaces(null)}
      onSaved={async () => {
        setEditingSpaces(null);
        setNotice(t('admin.identities.spacesSavedNotice'));
        await identities.reload();
      }}
    />}

    {editingPermissions && <PermissionsDialog
      identity={editingPermissions}
      bots={bots}
      onClose={() => setEditingPermissions(null)}
      onSaved={async () => {
        setEditingPermissions(null);
        setNotice(t('admin.identities.permissionsSavedNotice'));
        await identities.reload();
      }}
    />}

    {editingSearch && <SearchDialog
      identity={editingSearch}
      path={`${BASE_PATH}/${encodeURIComponent(editingSearch.id)}`}
      onClose={() => setEditingSearch(null)}
      onSaved={async () => {
        setEditingSearch(null);
        setNotice(t('admin.identities.search.savedNotice'));
        await identities.reload();
      }}
    />}

    {editingAuth && <AuthDialog
      identity={editingAuth}
      certificates={certificates.items}
      onClose={() => setEditingAuth(null)}
      onSaved={async () => {
        setEditingAuth(null);
        setNotice(t('admin.identities.authSavedNotice'));
        await Promise.all([identities.reload(), certificates.reload()]);
      }}
    />}

    {issuedToken && <TokenDisplay identity={issuedToken} onClose={() => { setIssuedToken(null); setNotice(t('admin.identities.tokenSavedNotice')); }} />}

    {revoking && <ConfirmDialog
      title={t('admin.identities.revokeTitle')}
      body={<p>{t('admin.identities.revokeBodyPrefix')} <strong className="text-slate-950">{revoking.name}</strong>{t('admin.identities.revokeBodySuffix')}</p>}
      confirmLabel={t('admin.identities.revokeTitle')}
      onClose={() => setRevoking(null)}
      onConfirm={async () => {
        await apiSend(`${BASE_PATH}/${encodeURIComponent(revoking.id)}/revoke`, { method: 'POST' });
        setRevoking(null);
        setNotice(t('admin.identities.revokedNotice'));
        await identities.reload();
      }}
    />}

    {rotating && <ConfirmDialog
      title={t('admin.identities.rotate')}
      body={<p>{t('admin.identities.rotateBodyPrefix')} <strong className="text-slate-950">{rotating.name}</strong>{t('admin.identities.rotateBodySuffix')}</p>}
      confirmLabel={t('admin.identities.rotate')}
      onClose={() => setRotating(null)}
      onConfirm={async () => {
        await rotate(rotating);
        setRotating(null);
      }}
    />}
  </div>;
}

/**
 * Authentication mode plus, for the two mTLS modes, the centrally managed
 * client certificate (Admin › Betrieb › Client-Zertifikate). Shared by the
 * create dialog and AuthDialog.
 */
function AuthFields({ mode, certificateId, certificates, onModeChange, onCertificateChange }: {
  mode: AuthMode;
  certificateId: string;
  certificates: ClientCertificate[];
  onModeChange: (mode: AuthMode) => void;
  onCertificateChange: (id: string) => void;
}) {
  const { t } = useI18n();
  return <>
    <Field label={t('admin.identities.authModeLabel')} hint={t(`admin.identities.authModeHint.${mode}`)}>
      <select className={inputClass} value={mode} onChange={event => onModeChange(event.target.value as AuthMode)}>
        {AUTH_MODES.map(option => <option key={option} value={option}>{t(`admin.identities.authMode.${option}`)}</option>)}
      </select>
    </Field>
    {mode !== 'bearer' && (certificates.length ? <Field label={t('admin.identities.certificateLabel')} hint={t('admin.identities.certificateHint')}>
      <select className={inputClass} required value={certificateId} onChange={event => onCertificateChange(event.target.value)}>
        <option value="">{t('admin.identities.certificatePlaceholder')}</option>
        {certificates.map(certificate => <option key={certificate.id} value={certificate.id}>{certificate.name} ({shortFingerprint(certificate.fingerprint_sha256)})</option>)}
      </select>
    </Field> : <p className="text-sm text-amber-700">{t('admin.identities.noCertificates')}</p>)}
  </>;
}

/** The knowledge spaces granted to an identity. Shared by the create dialog and SpacesDialog. */
function SpacesField({ spaces, selected, onChange }: {
  spaces: Pick<KnowledgeSpace, 'slug'>[];
  selected: string[];
  onChange: (slugs: string[]) => void;
}) {
  const { t } = useI18n();
  const toggle = (slug: string) => onChange(selected.includes(slug) ? selected.filter(item => item !== slug) : [...selected, slug]);
  return <fieldset>
    <legend className="text-sm font-medium text-slate-700">{t('admin.identities.knowledgeSpacesLegend')}</legend>
    <p className="mt-1 text-xs text-slate-400">{t('admin.identities.knowledgeSpacesHint')}</p>
    {spaces.length ? <div className="mt-2 grid max-h-36 gap-2 overflow-y-auto rounded-xl border border-slate-200 p-3 sm:grid-cols-2">
      {spaces.map(space => <label key={space.slug} className="flex items-center gap-2 text-sm text-slate-700">
        <input type="checkbox" checked={selected.includes(space.slug)} onChange={() => toggle(space.slug)} />{space.slug}
      </label>)}
    </div> : <p className="mt-2 text-sm text-amber-700">{t('admin.identities.noSpacesAvailable')}</p>}
  </fieldset>;
}

/** The gateway and Weave-Ingest see no client certificate, so they reject identities that need one. */
function BearerOnlyNotice({ authMode, scopes }: { authMode: AuthMode; scopes: Scope[] }) {
  const { t } = useI18n();
  if (authMode === 'bearer' || !scopes.some(scope => scope !== 'search')) return null;
  return <p role="status" className="text-sm text-amber-700">{t('admin.identities.bearerOnlyScopes')}</p>;
}

/** What an identity may do. Shared by the create dialog and PermissionsDialog. */
function ScopesField({ selected, onChange }: { selected: Scope[]; onChange: (scopes: Scope[]) => void }) {
  const { t } = useI18n();
  const toggle = (scope: Scope) => onChange(selected.includes(scope) ? selected.filter(item => item !== scope) : [...selected, scope]);
  return <fieldset>
    <legend className="text-sm font-medium text-slate-700">{t('admin.identities.scopesLegend')}</legend>
    <p className="mt-1 text-xs text-slate-400">{t('admin.identities.scopesHint')}</p>
    <div className="mt-2 space-y-3 rounded-xl border border-slate-200 p-3">
      {SCOPES.map(scope => <div key={scope}>
        <label className="flex items-center gap-2 text-sm text-slate-700">
          <input type="checkbox" checked={selected.includes(scope)} aria-describedby={`identity-scope-${scope}-hint`} onChange={() => toggle(scope)} />{t(`admin.identities.scope.${scope}`)}
        </label>
        <p id={`identity-scope-${scope}-hint`} className="mt-1 pl-5 text-xs text-[var(--muted)]">{t(`admin.identities.scopeHint.${scope}`)}</p>
      </div>)}
    </div>
  </fieldset>;
}

/**
 * The bots an identity may chat with. Shared by the create dialog and
 * PermissionsDialog. Stays editable without the chat scope: a bot cannot be
 * deleted while an identity names it, so the grant must remain removable.
 */
function BotsField({ bots, granted = [], chat, selected, onChange }: {
  bots: BotList;
  /** Bots already granted: one missing from the list (deleted, or the list is unavailable) stays visible. */
  granted?: string[];
  chat: boolean;
  selected: string[];
  onChange: (ids: string[]) => void;
}) {
  const { t } = useI18n();
  const toggle = (id: string) => onChange(selected.includes(id) ? selected.filter(item => item !== id) : [...selected, id]);
  const missing = granted.filter(id => !bots.items.some(bot => bot.id === id));
  const options: BotOption[] = [...bots.items, ...missing.map(id => ({ id }))];
  return <fieldset>
    <legend className="text-sm font-medium text-slate-700">{t('admin.identities.botsLegend')}</legend>
    <p className="mt-1 text-xs text-slate-400">{t('admin.identities.botsHint')}</p>
    {!chat ? <p role="status" className="mt-2 text-sm text-amber-700">{t('admin.identities.botsNeedChat')}</p>
      : !selected.length && <p role="status" className="mt-2 text-sm text-amber-700">{t('admin.identities.botsNoneSelected')}</p>}
    {bots.error && <p role="alert" className="mt-2 text-sm text-amber-700">{t('admin.identities.botsUnavailable', { error: bots.error })}</p>}
    {bots.loading && <p className="mt-2 text-sm text-[var(--muted)]">{t('admin.identities.botsLoading')}</p>}
    {options.length ? <div className="mt-2 grid max-h-36 gap-2 overflow-y-auto rounded-xl border border-slate-200 p-3 sm:grid-cols-2">
      {options.map(bot => <label key={bot.id} className="flex items-center gap-2 text-sm text-slate-700">
        <input type="checkbox" checked={selected.includes(bot.id)} onChange={() => toggle(bot.id)} />{bot.name ? `${bot.name} (${bot.id})` : bot.id}
      </label>)}
    </div> : !bots.loading && !bots.error && <p className="mt-2 text-sm text-amber-700">{t('admin.identities.noBotsAvailable')}</p>}
  </fieldset>;
}

function CreateDialog({ spaces, bots, certificates, onClose, onCreated }: {
  spaces: KnowledgeSpace[];
  bots: BotList;
  certificates: ClientCertificate[];
  onClose: () => void;
  onCreated: (created: TechnicalIdentityCreateResponse) => Promise<void>;
}) {
  const { t } = useI18n();
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [collections, setCollections] = useState<string[]>([]);
  const [scopes, setScopes] = useState(DEFAULT_SCOPES);
  const [allowedBots, setAllowedBots] = useState<string[]>([]);
  const [expiresInDays, setExpiresInDays] = useState('');
  const [authMode, setAuthMode] = useState<AuthMode>('bearer');
  const [certificateId, setCertificateId] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const canSave = Boolean(name.trim() && !saving && (authMode === 'bearer' || certificateId));

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!canSave) return;
    setSaving(true); setError(null);
    try {
      const created = await apiJson<TechnicalIdentityCreateResponse>(BASE_PATH, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name,
          description: description || null,
          allowed_collections: collections,
          scopes,
          allowed_bots: allowedBots,
          expires_in_days: expiresInDays.trim() ? Number(expiresInDays) : null,
          auth_mode: authMode,
          client_certificate_id: authMode === 'bearer' ? null : certificateId,
        }),
      });
      await onCreated(created);
    } catch (err) { setError(errorMessage(err)); setSaving(false); }
  }

  return <Modal title={t('admin.identities.createModalTitle')} onClose={onClose}>
    <ErrorNotice message={error} />
    <form className="space-y-5" onSubmit={save}>
      <Field label={t('admin.identities.nameLabel')} hint={t('admin.identities.nameHint')}><input className={inputClass} required value={name} onChange={event => setName(event.target.value)} placeholder={t('admin.identities.namePlaceholder')} /></Field>
      <Field label={t('admin.identities.descriptionLabel')}><textarea className={inputClass} rows={2} value={description} onChange={event => setDescription(event.target.value)} /></Field>
      <Field label={t('admin.identities.expiryLabel')} hint={t('admin.identities.expiryHint')}><input className={inputClass} type="number" min={1} max={3650} value={expiresInDays} onChange={event => setExpiresInDays(event.target.value)} placeholder={t('admin.identities.expiryPlaceholder')} /></Field>
      <AuthFields mode={authMode} certificateId={certificateId} certificates={certificates} onModeChange={setAuthMode} onCertificateChange={setCertificateId} />
      <ScopesField selected={scopes} onChange={setScopes} />
      <BearerOnlyNotice authMode={authMode} scopes={scopes} />
      <SpacesField spaces={spaces} selected={collections} onChange={setCollections} />
      <BotsField bots={bots} chat={scopes.includes('chat')} selected={allowedBots} onChange={setAllowedBots} />
      <div className="flex flex-wrap justify-end gap-2 border-t border-slate-100 pt-4">
        <Button type="button" variant="outline" onClick={onClose} disabled={saving}>{t('common.cancel')}</Button>
        <Button type="submit" disabled={!canSave}>{saving ? t('admin.identities.creating') : t('admin.identities.save')}</Button>
      </div>
    </form>
  </Modal>;
}

function SpacesDialog({ identity, spaces, onClose, onSaved }: {
  identity: TechnicalIdentity;
  spaces: KnowledgeSpace[];
  onClose: () => void;
  onSaved: () => Promise<void>;
}) {
  const { t } = useI18n();
  const [collections, setCollections] = useState(identity.allowed_collections);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // A granted space missing from the list (e.g. deleted since) stays visible,
  // so saving never drops or keeps a grant the admin cannot see.
  const missing = identity.allowed_collections.filter(slug => !spaces.some(space => space.slug === slug));
  const options = [...spaces, ...missing.map(slug => ({ slug }))];

  async function save(event: FormEvent) {
    event.preventDefault();
    if (saving) return;
    setSaving(true); setError(null);
    try {
      await apiJson<TechnicalIdentity>(`${BASE_PATH}/${encodeURIComponent(identity.id)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ allowed_collections: collections }),
      });
      await onSaved();
    } catch (err) { setError(errorMessage(err)); setSaving(false); }
  }

  return <Modal title={t('admin.identities.spacesModalTitle', { name: identity.name })} onClose={onClose}>
    <ErrorNotice message={error} />
    <form className="space-y-5" onSubmit={save}>
      <SpacesField spaces={options} selected={collections} onChange={setCollections} />
      <div className="flex flex-wrap justify-end gap-2 border-t border-slate-100 pt-4">
        <Button type="button" variant="outline" onClick={onClose} disabled={saving}>{t('common.cancel')}</Button>
        <Button type="submit" disabled={saving}>{saving ? t('admin.identities.authSaving') : t('admin.identities.authSave')}</Button>
      </div>
    </form>
  </Modal>;
}

function PermissionsDialog({ identity, bots, onClose, onSaved }: {
  identity: TechnicalIdentity;
  bots: BotList;
  onClose: () => void;
  onSaved: () => Promise<void>;
}) {
  const { t } = useI18n();
  const granted = identity.allowed_bots ?? [];
  const [scopes, setScopes] = useState(identity.scopes ?? DEFAULT_SCOPES);
  const [allowedBots, setAllowedBots] = useState(granted);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function save(event: FormEvent) {
    event.preventDefault();
    if (saving) return;
    setSaving(true); setError(null);
    try {
      await apiJson<TechnicalIdentity>(`${BASE_PATH}/${encodeURIComponent(identity.id)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ scopes, allowed_bots: allowedBots }),
      });
      await onSaved();
    } catch (err) { setError(errorMessage(err)); setSaving(false); }
  }

  return <Modal title={t('admin.identities.permissionsModalTitle', { name: identity.name })} onClose={onClose}>
    <ErrorNotice message={error} />
    <form className="space-y-5" onSubmit={save}>
      <ScopesField selected={scopes} onChange={setScopes} />
      <BearerOnlyNotice authMode={identity.auth_mode ?? 'bearer'} scopes={scopes} />
      <BotsField bots={bots} granted={granted} chat={scopes.includes('chat')} selected={allowedBots} onChange={setAllowedBots} />
      <div className="flex flex-wrap justify-end gap-2 border-t border-slate-100 pt-4">
        <Button type="button" variant="outline" onClick={onClose} disabled={saving}>{t('common.cancel')}</Button>
        <Button type="submit" disabled={saving}>{saving ? t('admin.identities.authSaving') : t('admin.identities.authSave')}</Button>
      </div>
    </form>
  </Modal>;
}

function AuthDialog({ identity, certificates, onClose, onSaved }: {
  identity: TechnicalIdentity;
  certificates: ClientCertificate[];
  onClose: () => void;
  onSaved: () => Promise<void>;
}) {
  const { t } = useI18n();
  const [authMode, setAuthMode] = useState<AuthMode>(identity.auth_mode ?? 'bearer');
  const [certificateId, setCertificateId] = useState(identity.client_certificate_id ?? '');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const canSave = Boolean(!saving && (authMode === 'bearer' || certificateId));

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!canSave) return;
    setSaving(true); setError(null);
    try {
      await apiJson<TechnicalIdentity>(`${BASE_PATH}/${encodeURIComponent(identity.id)}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          auth_mode: authMode,
          client_certificate_id: authMode === 'bearer' ? null : certificateId,
        }),
      });
      await onSaved();
    } catch (err) { setError(errorMessage(err)); setSaving(false); }
  }

  return <Modal title={t('admin.identities.authModalTitle', { name: identity.name })} onClose={onClose}>
    <ErrorNotice message={error} />
    <form className="space-y-5" onSubmit={save}>
      <AuthFields mode={authMode} certificateId={certificateId} certificates={certificates} onModeChange={setAuthMode} onCertificateChange={setCertificateId} />
      <BearerOnlyNotice authMode={authMode} scopes={identity.scopes ?? DEFAULT_SCOPES} />
      <div className="flex flex-wrap justify-end gap-2 border-t border-slate-100 pt-4">
        <Button type="button" variant="outline" onClick={onClose} disabled={saving}>{t('common.cancel')}</Button>
        <Button type="submit" disabled={!canSave}>{saving ? t('admin.identities.authSaving') : t('admin.identities.authSave')}</Button>
      </div>
    </form>
  </Modal>;
}

function TokenDisplay({ identity, onClose }: { identity: TechnicalIdentityCreateResponse; onClose: () => void }) {
  const { t } = useI18n();
  const [copied, setCopied] = useState(false);

  async function copy() {
    try {
      await navigator.clipboard.writeText(identity.token);
      setCopied(true);
    } catch {
      // Clipboard API unavailable — the token stays visible/selectable.
    }
  }

  return <Modal title={t('admin.identities.tokenModalTitle', { name: identity.name })} onClose={onClose}>
    <div className="rounded-xl border border-emerald-300 bg-emerald-50 p-4">
      <p className="text-sm font-semibold text-emerald-900">{t('admin.identities.tokenWarning')}</p>
      <div className="mt-2 flex items-center gap-2">
        <code className="flex-1 overflow-x-auto rounded-lg border border-emerald-200 bg-white px-3 py-2 text-xs text-slate-950">{identity.token}</code>
        <Button type="button" size="sm" variant="outline" onClick={copy}>
          {copied ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}
          {copied ? t('admin.identities.copied') : t('admin.identities.copy')}
        </Button>
      </div>
      <p className="mt-2 text-xs font-medium text-emerald-800">{t('admin.identities.afterCloseWarning', { prefix: identity.token_prefix })}</p>
    </div>
    {identity.auth_mode === 'mtls' && <p className="mt-3 text-sm text-slate-600">{t('admin.identities.tokenUnusedForMtls')}</p>}
    {identity.auth_mode === 'bearer_mtls' && <p className="mt-3 text-sm text-slate-600">{t('admin.identities.tokenWithCertificate')}</p>}
    <div className="mt-4 flex justify-end"><Button type="button" onClick={onClose}>{t('admin.identities.understood')}</Button></div>
  </Modal>;
}

function AuditList({ identityId }: { identityId: string }) {
  const { t } = useI18n();
  const [events, setEvents] = useState<AuditEvents>('all');
  return <div className="mt-3 border-t border-slate-100 pl-6 pt-3 text-xs text-slate-500">
    <select aria-label={t('admin.identities.auditFilter')} className={`${inputClass} mb-2 max-w-xs`} value={events} onChange={event => setEvents(event.target.value as AuditEvents)}>
      {AUDIT_EVENTS.map(value => <option key={value} value={value}>{t(`admin.identities.auditFilter.${value}`)}</option>)}
    </select>
    <AuditEntries key={events} path={`${BASE_PATH}/${encodeURIComponent(identityId)}/audit?events=${events}&limit=${AUDIT_LIMIT}`} />
  </div>;
}

function AuditEntries({ path }: { path: string }) {
  const { t, formatDate } = useI18n();
  const audit = useAdminList<AuditEntry>(path);
  if (audit.loading) return <p className="text-slate-400">{t('admin.identities.auditLoading')}</p>;
  if (audit.error) return <ErrorNotice message={audit.error} />;
  const date = (value: string) => formatDate(value, { dateStyle: 'medium', timeStyle: 'short' });
  return <>
    {!audit.items.length && <p className="text-slate-400">{t('admin.identities.auditEmpty')}</p>}
    <ul className="space-y-1">
      {audit.items.map(entry => <li key={entry.id}>
        <span className="font-medium text-slate-700">{entry.event}</span>
        {entry.actor && <span> · {entry.actor}</span>}
        <span> · {date(entry.created_at)}</span>
        {typeof entry.details.count === 'number' && entry.details.count > 1 && typeof entry.details.last_seen_at === 'string' &&
          <span> · {t('admin.identities.auditAttempts', { count: entry.details.count, date: date(entry.details.last_seen_at) })}</span>}
      </li>)}
    </ul>
    {audit.items.length === AUDIT_LIMIT && <p className="mt-2 text-slate-400">{t('admin.identities.auditLimited', { count: AUDIT_LIMIT })}</p>}
  </>;
}
