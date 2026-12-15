import { describe, expect, it } from 'vitest';
import { translate, type MessageKey, type MessageVars } from '@/i18n/messages';
import { testFailureDetail, testFailureMessage } from './use-import-source-test';

const de = (key: MessageKey, vars?: MessageVars) => translate('de', key, vars);
const en = (key: MessageKey, vars?: MessageVars) => translate('en', key, vars);
const blocked = { ok: false, detail: "'h' is not an allowed target", server_kind: null, code: 'private_target_blocked' as const };

describe('testFailureDetail', () => {
  it('maps a blocked internal target to the viewer’s localized explanation', () => {
    const website = { kind: 'website' as const, allow_private_target: false };
    expect(testFailureDetail(blocked, { isAdmin: false, source: website }, de)).toBe(de('portal.connections.privateTarget.blockedUser'));
    expect(testFailureDetail(blocked, { isAdmin: true, source: website }, de)).toBe(de('portal.connections.privateTarget.blockedAdmin'));
    expect(testFailureDetail(blocked, { isAdmin: true, source: { kind: 'api', allow_private_target: false } }, en)).toBe(en('portal.connections.privateTarget.blockedAdmin'));
    // Confluence has no per-connection release: admins are pointed at the allowlist alone.
    expect(testFailureDetail(blocked, { isAdmin: true, source: { kind: 'confluence' } }, de)).toBe(de('portal.connections.privateTarget.blockedAdminGlobal'));
    expect(testFailureDetail(blocked, { isAdmin: true, source: { kind: 'website', allow_private_target: true } }, de)).toBe(de('portal.connections.privateTarget.blockedReleased'));
    // Operator wording (allowlist, redirects) never reaches non-admins.
    expect(testFailureDetail(blocked, { isAdmin: false, source: { kind: 'website', allow_private_target: true } }, de)).toBe(de('portal.connections.privateTarget.blockedUser'));
    expect(en('portal.connections.privateTarget.blockedUser')).toMatch(/^This address is on an internal network/);
  });

  it('keeps the backend detail, in the UI language, for every other result', () => {
    const website = { kind: 'website' as const };
    expect(testFailureDetail({ ok: false, detail: 'HTTP 503', server_kind: null }, { isAdmin: false, source: website }, de)).toBe('HTTP 503');
    expect(testFailureDetail({ ok: false, detail: 'could not reach https://x: request to https://x timed out', server_kind: null }, { isAdmin: false, source: website }, de))
      .toBe('https://x konnte nicht erreicht werden: Zeitüberschreitung bei der Anfrage an https://x');
    expect(testFailureDetail({ ok: false, detail: null, server_kind: null, code: null }, { isAdmin: false, source: website }, de)).toBeNull();
    expect(testFailureMessage({ ok: false, detail: 'HTTP 503', server_kind: null }, { isAdmin: false, source: website }, de)).toBe('Verbindung fehlgeschlagen: HTTP 503');
    expect(testFailureMessage({ ok: false, detail: null, server_kind: null }, { isAdmin: false, source: website }, de)).toBe('Verbindung fehlgeschlagen');
  });
});
