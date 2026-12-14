'use client';

import { useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { usePathname } from 'next/navigation';
import {
  Bot,
  ChevronDown,
  Cloud,
  FolderOpen,
  Home,
  Settings,
  LogOut,
  MessageSquare,
  MessageSquareText,
  ArrowLeft,
  ArrowUpRight,
  FileText,
  GitCompare,
  HelpCircle,
  Activity,
  Gauge,
  Inbox,
  ListChecks,
  Server,
  ShieldCheck,
  UsersRound,
} from 'lucide-react';
import { useAuth } from '@/lib/auth-context';
import { firstName } from '@/lib/utils';
import { WeaveIngestLogo } from '@/components/weave-ingest-logo';
import { ThemeToggle } from '@/components/theme-toggle';
import { LanguageSwitch } from '@/i18n/language-switch';
import { useI18n } from '@/i18n/provider';
import type { MessageKey } from '@/i18n/messages';
import { resolveChatPublicUrl } from '@/lib/api-base';
import { loadWritableSpaces } from '@/lib/portal';
import { listOwnedBots } from '@/lib/bots';
import { useSidebarSummary } from '@/lib/activity';
import { SystemStatusIndicator } from '@/components/system-status-indicator';

type NavItem = { href: string; label: string; icon: typeof Home; badge?: number };
type T = (key: MessageKey, vars?: Record<string, string | number>) => string;

function portalNav(t: T, ownsBots: boolean, reviewsTasks: boolean): Omit<NavItem, 'badge'>[] {
  return [
    { href: '/', label: t('portal.nav.overview'), icon: Home },
    { href: '/documents', label: t('portal.nav.documents'), icon: FileText },
    // Prüfaufgaben: only for admins and owners/members of a space (the people who see tasks).
    ...(reviewsTasks ? [{ href: '/pruefaufgaben', label: t('portal.nav.reviewTasks'), icon: ListChecks }] : []),
    // Feedbacks: the anonymous chat ratings (components/portal/review-tasks.tsx FeedbackPage), same audience as Prüfaufgaben.
    ...(reviewsTasks ? [{ href: '/rueckmeldungen', label: t('portal.nav.feedback'), icon: MessageSquareText }] : []),
    // Änderungen: everybody may follow changes in the spaces they can read.
    { href: '/aenderungen', label: t('portal.nav.changes'), icon: GitCompare },
    { href: '/knowledge', label: t('portal.nav.knowledgeSpaces'), icon: FolderOpen },
    // Right below the knowledge spaces, whose sources use them.
    { href: '/connections', label: t('portal.chrome.breadcrumb.connections'), icon: Cloud },
    // Only for bot owners (ADR 0008); everybody else has nothing to maintain there.
    ...(ownsBots ? [{ href: '/bots', label: t('portal.nav.bots'), icon: Bot }] : []),
  ];
}

function adminNav(t: T, botAdminOnly: boolean): NavItem[] {
  // Bot admins only manage bots, which live on the Wissen page.
  if (botAdminOnly) return [{ href: '/admin/ki', label: t('portal.nav.admin.knowledge'), icon: FolderOpen }];
  return [
    { href: '/admin', label: t('portal.nav.overview'), icon: Home },
    { href: '/admin/konten', label: t('portal.nav.admin.people'), icon: UsersRound },
    { href: '/admin/ki', label: t('portal.nav.admin.knowledge'), icon: FolderOpen },
    { href: '/admin/verarbeitung', label: t('portal.nav.admin.processing'), icon: Inbox },
    { href: '/admin/betrieb', label: t('portal.nav.admin.operations'), icon: Server },
    { href: '/admin/benchmark', label: t('portal.nav.admin.benchmark'), icon: Gauge },
    { href: '/admin/status', label: t('portal.nav.admin.systemStatus'), icon: Activity },
  ];
}

// Pages shown as tabs under one sidebar entry (see components/portal/page-tabs.tsx).
const NAV_ALIASES: Record<string, string[]> = {
  '/documents': ['/jobs', '/reviews', '/processing'],
  // Imports and new sources are started from Verbindungen.
  '/connections': ['/imports', '/sources/new'],
};

function isActive(href: string, pathname: string): boolean {
  if (href === '/' || href === '/admin') return pathname === href;
  return [href, ...(NAV_ALIASES[href] ?? [])].some((base) => pathname === base || pathname.startsWith(`${base}/`));
}

export function SidebarNav({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const pathname = usePathname();
  const drawerRef = useRef<HTMLDivElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const { user, logout } = useAuth();
  const { t } = useI18n();
  const [helpOpen, setHelpOpen] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const [ownsBots, setOwnsBots] = useState(false);
  const [maintainsSpace, setMaintainsSpace] = useState(false);
  // Lazy initializer (not an effect): resolveChatPublicUrl() only ever reads
  // a value injected before hydration (see runtime-env.js) and never
  // changes during the page's lifetime.
  const [chatUrl] = useState<string | null>(() => resolveChatPublicUrl());
  const isAdminArea = pathname.startsWith('/admin');
  const isBotAdmin = user?.role === 'bot_admin';
  // One summary request (lib/activity.ts) per navigation, 20 s poll and
  // inbox/feed change event: the badges below, and the mark weaves while any
  // job or import run is in progress.
  const { counts, active: activeWork } = useSidebarSummary(Boolean(user), pathname);
  const adminHome = isBotAdmin ? '/admin/ki' : '/admin';
  const seesReviewTasks = user?.role === 'admin' || maintainsSpace;
  // Dokumente = documents waiting for review; Prüfaufgaben = active tasks
  // (only for those who see the inbox); Änderungen = unread notifications.
  const badges: Record<string, number | null> = {
    '/documents': counts?.review_documents ?? null,
    '/pruefaufgaben': seesReviewTasks ? counts?.review_tasks_open ?? null : null,
    '/aenderungen': counts?.changes_unread ?? null,
  };
  const navItems: NavItem[] = isAdminArea ? adminNav(t, isBotAdmin) : portalNav(t, ownsBots, seesReviewTasks).map((item) => (item.href in badges ? { ...item, badge: badges[item.href] ?? undefined } : item));

  // Whether the caller owns or is a member of any space: only those (and
  // admins) see Prüfaufgaben, so readers get no empty inbox entry.
  useEffect(() => {
    if (!user || user.role === 'admin') return;
    let cancelled = false;
    loadWritableSpaces()
      .then((spaces) => { if (!cancelled) setMaintainsSpace(spaces.length > 0); })
      .catch(() => { if (!cancelled) setMaintainsSpace(false); });
    return () => { cancelled = true; };
  }, [user]);

  useEffect(() => {
    if (!user) return;
    const controller = new AbortController();
    listOwnedBots(controller.signal).then(data => setOwnsBots(data.items.length > 0)).catch(() => setOwnsBots(false));
    return () => controller.abort();
  }, [user]);

  useEffect(() => {
    function onPointerDown(e: PointerEvent) {
      if (open && drawerRef.current && !drawerRef.current.contains(e.target as Node)) onOpenChange(false);
      if (menuOpen && menuRef.current && !menuRef.current.contains(e.target as Node)) setMenuOpen(false);
    }
    document.addEventListener('pointerdown', onPointerDown);
    return () => document.removeEventListener('pointerdown', onPointerDown);
  }, [open, menuOpen, onOpenChange]);

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.key !== 'Escape') return;
      onOpenChange(false);
      setMenuOpen(false);
    }
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [onOpenChange]);

  return (
    <>
      {open && <div className="fixed inset-0 z-40 bg-black/40 lg:hidden" aria-hidden="true" onClick={() => onOpenChange(false)} />}

      <div
        ref={drawerRef}
        className={`fixed left-0 top-0 z-40 flex h-full w-64 flex-col gap-3.5 overflow-y-auto border-r border-[var(--line)] bg-[var(--surface)] p-3.5 shadow-2xl transition-[transform,translate,visibility] duration-200 lg:visible lg:translate-x-0 lg:shadow-none ${open ? 'visible translate-x-0' : 'invisible -translate-x-full'}`}
      >
        <Link href={isAdminArea ? adminHome : '/'} onClick={() => onOpenChange(false)} className="flex items-center gap-2.5 px-1.5 pb-1.5 pt-0.5 text-[var(--ink)] no-underline">
          <WeaveIngestLogo className="h-8 w-8 flex-shrink-0" animation={activeWork ? 'loop' : undefined} />
          <span>
            <span className="block text-[19px] font-bold leading-tight tracking-tight">Weave</span>
            <span className="block text-[11.5px] font-medium text-[var(--muted)]">{isAdminArea ? t('portal.chrome.adminSubtitle') : t('portal.chrome.portalSubtitle')}</span>
          </span>
        </Link>

        {!isAdminArea && chatUrl && (
          <a
            href={chatUrl}
            target="_blank"
            rel="noreferrer"
            className="flex min-h-10 items-center gap-2.5 rounded-[var(--radius-control)] bg-[var(--accent)] px-3 text-[13.5px] font-semibold text-[var(--on-accent)] no-underline transition hover:bg-[var(--accent-hover)]"
          >
            <MessageSquare className="h-4 w-4 flex-shrink-0" aria-hidden="true" />
            <span className="flex-1">{t('portal.chrome.openChat')}</span>
            <ArrowUpRight className="h-[15px] w-[15px] flex-shrink-0 opacity-80" aria-hidden="true" />
          </a>
        )}

        <nav aria-label={isAdminArea ? t('portal.chrome.adminSubtitle') : t('portal.chrome.mainNav')} className="flex flex-1 flex-col gap-0.5">
          {navItems.map(({ href, label, icon: Icon, badge }) => {
            const active = isActive(href, pathname);
            return (
              <Link
                key={href}
                href={href}
                aria-current={active ? 'page' : undefined}
                onClick={() => onOpenChange(false)}
                className={`shell-nav-link flex min-h-10 items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-[13.5px] font-medium text-[var(--ink-2)] no-underline transition hover:bg-[var(--hover)] hover:text-[var(--ink)]`}
              >
                <Icon className="h-[18px] w-[18px] flex-shrink-0 text-[var(--muted)]" aria-hidden="true" />
                {label}
                {Boolean(badge) && (
                  <span className="ml-auto inline-grid h-5 min-w-[22px] place-items-center rounded-full bg-[var(--warn-bg)] px-1.5 text-[11.5px] font-bold text-[var(--warn)]">
                    {badge}
                  </span>
                )}
              </Link>
            );
          })}
        </nav>

        <div className="mt-auto grid gap-2.5">
          {isAdminArea ? (
            <Link href="/" onClick={() => onOpenChange(false)} className="flex items-center gap-2 rounded-lg px-2.5 py-2 text-[13px] font-medium text-[var(--ink-2)] no-underline hover:bg-[var(--hover)]">
              <ArrowLeft className="h-4 w-4" aria-hidden="true" />
              {t('portal.chrome.backToWorkspace')}
            </Link>
          ) : (
            <>
              <button
                type="button"
                onClick={() => setHelpOpen((v) => !v)}
                aria-expanded={helpOpen}
                className="flex min-h-10 items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-left text-[13.5px] font-medium text-[var(--ink-2)] transition hover:bg-[var(--hover)] hover:text-[var(--ink)]"
              >
                <HelpCircle className="h-[18px] w-[18px] flex-shrink-0 text-[var(--muted)]" aria-hidden="true" />
                {t('portal.chrome.help')}
              </button>
              {helpOpen && (
                <p className="-mt-1.5 px-2.5 pb-0.5 text-xs leading-relaxed text-[var(--muted)]">
                  {t('portal.chrome.helpText')}
                </p>
              )}
            </>
          )}

          {user && <SystemStatusIndicator isAdmin={user.role === 'admin'} onNavigate={() => onOpenChange(false)} />}

          {user && (
            <div ref={menuRef} className="relative border-t border-[var(--line)] pt-2.5">
              {menuOpen && (
                <div role="menu" className="shell-profile-menu">
                  <Link role="menuitem" href="/settings" onClick={() => { setMenuOpen(false); onOpenChange(false); }} className="flex min-h-10 items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-[13.5px] font-medium text-[var(--ink-2)] no-underline hover:bg-[var(--hover)] hover:text-[var(--ink)]">
                    <Settings className="h-4 w-4 text-[var(--muted)]" aria-hidden="true" />
                    {t('portal.chrome.settings')}
                  </Link>
                  <ThemeToggle menuLabel={t('portal.chrome.colorScheme')} />
                  <div role="menuitem" className="flex min-h-10 items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-[13.5px] font-medium text-[var(--ink-2)]">
                    <LanguageSwitch persist />
                  </div>
                  {user.role !== 'user' && (
                    <Link role="menuitem" href={adminHome} onClick={() => { setMenuOpen(false); onOpenChange(false); }} className="flex min-h-10 items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-[13.5px] font-medium text-[var(--ink-2)] no-underline hover:bg-[var(--hover)] hover:text-[var(--ink)]">
                      <ShieldCheck className="h-4 w-4 text-[var(--muted)]" aria-hidden="true" />
                      {t('portal.chrome.adminSubtitle')}
                    </Link>
                  )}
                  <button type="button" role="menuitem" onClick={() => void logout()} className="flex min-h-10 w-full items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-left text-[13.5px] font-medium text-[var(--ink-2)] hover:bg-[var(--hover)] hover:text-[var(--ink)]">
                    <LogOut className="h-4 w-4 text-[var(--muted)]" aria-hidden="true" />
                    {t('portal.chrome.logout')}
                  </button>
                </div>
              )}
              <button
                type="button"
                onClick={() => setMenuOpen((v) => !v)}
                aria-haspopup="menu"
                aria-expanded={menuOpen}
                className="flex w-full items-center gap-2.5 rounded-lg px-1.5 py-1 text-left transition hover:bg-[var(--hover)]"
              >
                <span className="grid h-8 w-8 flex-shrink-0 place-items-center rounded-full bg-[var(--accent-soft)] text-xs font-bold text-[var(--accent-ink)]">
                  {user.username.slice(0, 2).toUpperCase()}
                </span>
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-[13px] font-semibold text-[var(--ink)]" title={user.username}>{firstName(user.username)}</span>
                  <span className="block text-[11.5px] uppercase tracking-wide text-[var(--muted)]">{user.role === 'admin' ? t('portal.chrome.admin') : isBotAdmin ? t('portal.chrome.botAdmin') : t('portal.chrome.member')}</span>
                </span>
                <ChevronDown className={`h-4 w-4 flex-shrink-0 text-[var(--muted)] transition-transform ${menuOpen ? 'rotate-180' : ''}`} aria-hidden="true" />
              </button>
            </div>
          )}
        </div>
      </div>
    </>
  );
}
