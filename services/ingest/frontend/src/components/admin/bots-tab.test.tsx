// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { apiFetch, apiJson } from '@/lib/api';
import { BotsTab } from './bots-tab';

vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiFetch: vi.fn(),
  apiJson: vi.fn(),
}));

const json = vi.mocked(apiJson);
const fetcher = vi.mocked(apiFetch);
const savedBot = {
  id: 'service-assistent',
  name: 'Service-Assistent',
  description: 'Antwortet über n8n.',
  enabled: true,
  webhook_url: 'https://n8n.example.com/webhook/service',
  streaming: false,
  has_auth_token: false,
  timeout_seconds: 120,
  public: false,
  grants: [{ user_id: null, team_id: 'team-1', role: 'user', name: 'Service' }],
  collections: ['servicewissen'],
  require_sources: true,
  no_context_reply: 'Keine Belege.',
  created_at: '2026-09-04T08:00:00Z',
  updated_at: '2026-09-04T08:00:00Z',
};

beforeEach(() => {
  json.mockReset();
  fetcher.mockReset();
  json.mockImplementation(async (path, init) => {
    if (init?.method === 'POST') return savedBot;
    if (path === '/api/v1/auth/admin/bots') return { items: [] };
    if (path === '/api/v1/auth/admin/teams') return { items: [{ id: 'team-1', name: 'Service', created_at: '2026-09-04T08:00:00Z' }] };
    if (path === '/api/v1/collections') return { items: [{ collection_id: 'area-1', slug: 'servicewissen', name: 'Servicewissen', description: null, visibility: 'restricted', grants: [], can_manage: true }] };
    if (path === '/api/v1/auth/admin/chat-provider/endpoints') return { items: [{ id: 'default', name: '', model: 'central', enabled: true }, { id: 'tools-llm', name: 'Tool-Modell', model: 'tool-chat', enabled: true, supports_tools: true }] };
    throw new Error(`unexpected request: ${path}`);
  });
  fetcher.mockResolvedValue({ ok: true } as Response);
});

afterEach(cleanup);

/** Jumps to a step of the bot configuration flow. */
function step(name: RegExp) {
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Schritte der Bot-Konfiguration' })).getByRole('button', { name }));
}

it('starts new bots as LLM bots and labels the dialog accordingly', async () => {
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bot hinzufügen' }));

  expect(screen.getByRole('heading', { name: 'LLM-Bot hinzufügen' })).toBeTruthy();
  expect((screen.getByRole('combobox', { name: 'Bot-Typ' }) as HTMLSelectElement).value).toBe('llm');
  step(/Verhalten/);
  expect(screen.getByRole('textbox', { name: 'System-Prompt' })).toBeTruthy();
});

it('walks through the steps with Weiter and saves only from the review', async () => {
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bot hinzufügen' }));
  expect(screen.queryByRole('button', { name: 'Bot speichern' })).toBeNull();
  for (let index = 0; index < 5; index += 1) fireEvent.click(screen.getByRole('button', { name: 'Weiter' }));
  expect(within(screen.getByRole('navigation', { name: 'Schritte der Bot-Konfiguration' })).getByRole('button', { name: /Überprüfen/ }).getAttribute('aria-current')).toBe('step');
  expect(screen.getByRole('alert').textContent).toContain('Bot-ID fehlt');
  expect((screen.getByRole('button', { name: 'Bot speichern' }) as HTMLButtonElement).disabled).toBe(true);
});

it('creates a scoped n8n bot and keeps pending bearer delivery disabled', async () => {
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bot hinzufügen' }));

  fireEvent.change(screen.getByRole('combobox', { name: 'Bot-Typ' }), { target: { value: 'n8n' } });
  fireEvent.change(screen.getByRole('textbox', { name: /^Bot-ID/ }), { target: { value: 'service-assistent' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Anzeigename' }), { target: { value: 'Service-Assistent' } });
  step(/Verhalten/);
  fireEvent.change(screen.getByRole('textbox', { name: /^n8n-Webhook/ }), { target: { value: 'https://n8n.example.com/webhook/service' } });
  const streaming = screen.getByRole('switch', { name: /n8n-Streaming/ }) as HTMLButtonElement;
  const bearer = screen.getByLabelText(/^Bearer-Token/) as HTMLInputElement;
  expect(streaming.disabled).toBe(false);
  expect(bearer.disabled).toBe(true);
  step(/Wissen$/);
  fireEvent.click(screen.getByRole('checkbox', { name: 'Servicewissen' }));
  step(/Freigabe/);
  fireEvent.click(screen.getByRole('checkbox', { name: 'Service' }));
  step(/Überprüfen/);

  fireEvent.click(screen.getByRole('button', { name: 'Bot speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const mutation = json.mock.calls.find(([, init]) => init?.method === 'POST');
  const body = JSON.parse(mutation?.[1]?.body as string);
  expect(body.id).toBe('service-assistent');
  expect(body.public).toBe(false);
  expect(body.grants).toEqual([{ team_id: 'team-1', role: 'user' }]);
  expect(body.collections).toEqual(['servicewissen']);
  expect(body.streaming).toBe(false);
  expect(body.auth_token).toBeNull();
  expect(await screen.findByText(/Bot-Konfiguration gespeichert/)).toBeTruthy();
});

it('shows the subagent step only for LLM bots, with agent mode off by default', async () => {
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bot hinzufügen' }));

  step(/Subagenten/);
  const agentToggle = screen.getByRole('switch', { name: /Agentenmodus/ }) as HTMLButtonElement;
  expect(agentToggle.getAttribute('aria-checked')).toBe('false');
  expect(screen.queryByRole('button', { name: 'Subagent hinzufügen' })).toBeNull();

  step(/Grundlagen/);
  fireEvent.change(screen.getByRole('combobox', { name: 'Bot-Typ' }), { target: { value: 'n8n' } });
  expect(within(screen.getByRole('navigation', { name: 'Schritte der Bot-Konfiguration' })).queryByRole('button', { name: /Subagenten/ })).toBeNull();
});

it('blocks saving an enabled agent mode with no subagent, then allows it once one is added and filled in', async () => {
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bot hinzufügen' }));

  fireEvent.change(screen.getByRole('textbox', { name: /^Bot-ID/ }), { target: { value: 'agent-bot' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Anzeigename' }), { target: { value: 'Agent Bot' } });
  step(/Verhalten/);
  fireEvent.change(screen.getByRole('textbox', { name: 'System-Prompt' }), { target: { value: 'Antworte anhand der Recherche.' } });

  step(/Subagenten/);
  fireEvent.click(screen.getByRole('switch', { name: /Agentenmodus/ }));
  expect(screen.getByText(/Mindestens ein Subagent ist erforderlich/)).toBeTruthy();
  step(/Überprüfen/);
  expect((screen.getByRole('button', { name: 'Bot speichern' }) as HTMLButtonElement).disabled).toBe(true);

  step(/Subagenten/);
  fireEvent.click(screen.getByRole('button', { name: 'Subagent hinzufügen' }));
  expect(screen.getByText(/Der fachliche Auftrag darf nicht leer sein/)).toBeTruthy();
  expect(screen.getByText(/Mindestens ein Wissensbereich ist erforderlich/)).toBeTruthy();

  fireEvent.change(screen.getByRole('textbox', { name: 'Name' }), { target: { value: 'IT Support' } });
  expect((screen.getByRole('textbox', { name: /^ID \(Slug\)/ }) as HTMLInputElement).value).toBe('it-support');

  fireEvent.change(screen.getByRole('textbox', { name: 'Fachlicher Auftrag' }), { target: { value: 'Beantwortet IT-Fragen.' } });
  fireEvent.click(screen.getByRole('checkbox', { name: 'Servicewissen' }));
  expect(screen.queryByRole('alert')).toBeNull();
  fireEvent.change(await screen.findByRole('combobox', { name: /^LLM-Endpunkt des Subagenten/ }), { target: { value: 'tools-llm' } });

  step(/Überprüfen/);
  expect((screen.getByRole('button', { name: 'Bot speichern' }) as HTMLButtonElement).disabled).toBe(false);
  fireEvent.click(screen.getByRole('button', { name: 'Bot speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const mutation = json.mock.calls.find(([, init]) => init?.method === 'POST');
  const body = JSON.parse(mutation?.[1]?.body as string);
  expect(body.agent).toEqual({
    enabled: true,
    subagents: [{
      id: 'it-support', name: 'IT Support', description: null, mission: 'Beantwortet IT-Fragen.',
      collections: ['servicewissen'], filters: {}, include_uncollected: false, model: null, endpoint: 'tools-llm',
      limits: { max_searches: 3, max_results: 5, timeout_seconds: 60 },
    }],
    limits: { max_parallel: 3, max_followups: 1, budget_searches: 9, timeout_seconds: 120 },
  });
});

it('sends agent: null and leaves out documents without a space for a new bot', async () => {
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bot hinzufügen' }));

  fireEvent.change(screen.getByRole('textbox', { name: /^Bot-ID/ }), { target: { value: 'plain-bot' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Anzeigename' }), { target: { value: 'Plain Bot' } });
  step(/Verhalten/);
  fireEvent.change(screen.getByRole('textbox', { name: 'System-Prompt' }), { target: { value: 'Antworte normal.' } });
  step(/Überprüfen/);

  fireEvent.click(screen.getByRole('button', { name: 'Bot speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const mutation = json.mock.calls.find(([, init]) => init?.method === 'POST');
  const body = JSON.parse(mutation?.[1]?.body as string);
  expect(body.agent).toBeNull();
  expect(body.include_uncollected).toBe(false);
  // New bots leave the hit counts to the central default.
  expect(body.top_k).toBeNull();
  expect(body.final_k).toBeNull();
});

it('leaves empty hit counts to the central default and checks final_k against top_k only when both are set', async () => {
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bot hinzufügen' }));

  fireEvent.change(screen.getByRole('textbox', { name: /^Bot-ID/ }), { target: { value: 'k-bot' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Anzeigename' }), { target: { value: 'K Bot' } });
  step(/Verhalten/);
  fireEvent.change(screen.getByRole('textbox', { name: 'System-Prompt' }), { target: { value: 'Antworte normal.' } });
  step(/Wissen$/);
  fireEvent.click(screen.getByRole('switch', { name: 'Wissen durchsuchen' }));
  const topK = screen.getByRole('spinbutton', { name: /^Top-K/ }) as HTMLInputElement;
  const finalK = screen.getByRole('spinbutton', { name: /^Final-K/ }) as HTMLInputElement;
  expect(topK.value).toBe('');
  expect(topK.placeholder).toBe('Zentraler Standard');
  expect(finalK.value).toBe('');

  fireEvent.change(topK, { target: { value: '5' } });
  fireEvent.change(finalK, { target: { value: '10' } });
  expect(screen.getAllByText('Final-K darf nicht größer als Top-K sein.').length).toBeGreaterThan(0);
  step(/Überprüfen/);
  expect((screen.getByRole('button', { name: 'Bot speichern' }) as HTMLButtonElement).disabled).toBe(true);

  // Switching the search off hides the fields but keeps the check: the values are still saved.
  step(/^3 ?Wissen/);
  fireEvent.click(screen.getByRole('switch', { name: 'Wissen durchsuchen' }));
  step(/Überprüfen/);
  expect(screen.getByRole('alert').textContent).toContain('Final-K darf nicht größer als Top-K sein.');
  expect((screen.getByRole('button', { name: 'Bot speichern' }) as HTMLButtonElement).disabled).toBe(true);

  step(/^3 ?Wissen/);
  fireEvent.click(screen.getByRole('switch', { name: 'Wissen durchsuchen' }));
  fireEvent.change(screen.getByRole('spinbutton', { name: /^Top-K/ }), { target: { value: '' } });
  expect(screen.queryByText('Final-K darf nicht größer als Top-K sein.')).toBeNull();
  step(/Überprüfen/);
  fireEvent.click(screen.getByRole('button', { name: 'Bot speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'POST')?.[1]?.body as string);
  expect(body.top_k).toBeNull();
  expect(body.final_k).toBe(10);
});

it('sends the chosen LLM endpoint and the endpoints offered in the chat', async () => {
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bot hinzufügen' }));

  fireEvent.change(screen.getByRole('textbox', { name: /^Bot-ID/ }), { target: { value: 'tool-bot' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Anzeigename' }), { target: { value: 'Tool Bot' } });
  step(/Verhalten/);
  fireEvent.change(screen.getByRole('textbox', { name: 'System-Prompt' }), { target: { value: 'Antworte normal.' } });
  fireEvent.change(await screen.findByRole('combobox', { name: /^LLM-Endpunkt/ }), { target: { value: 'tools-llm' } });
  fireEvent.click(screen.getByRole('checkbox', { name: 'Zentraler Endpunkt' }));
  step(/Überprüfen/);

  fireEvent.click(screen.getByRole('button', { name: 'Bot speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'POST')?.[1]?.body as string);
  expect(body).toMatchObject({ llm_endpoint: 'tools-llm', llm_endpoints: ['default'] });
});

it('sends the intake question and blocked topics', async () => {
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bot hinzufügen' }));

  fireEvent.change(screen.getByRole('textbox', { name: /^Bot-ID/ }), { target: { value: 'fk-bot' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Anzeigename' }), { target: { value: 'FK Bot' } });
  step(/Verhalten/);
  fireEvent.change(screen.getByRole('textbox', { name: 'System-Prompt' }), { target: { value: 'Antworte normal.' } });
  fireEvent.click(screen.getByRole('switch', { name: 'Einstiegsfrage zu Gesprächsbeginn stellen' }));
  fireEvent.change(screen.getByRole('textbox', { name: /^Frage/ }), { target: { value: ' Welche Beschäftigungsart? ' } });
  fireEvent.change(screen.getByRole('textbox', { name: /^Antwortmöglichkeiten/ }), { target: { value: 'Vollzeit\n\nTeilzeit ' } });
  fireEvent.click(screen.getByRole('button', { name: 'Thema hinzufügen' }));
  fireEvent.change(screen.getByRole('textbox', { name: /^Name/ }), { target: { value: 'Politik' } });
  fireEvent.change(screen.getByRole('textbox', { name: /^Stichwörter/ }), { target: { value: 'partei, wahlen,' } });
  step(/Überprüfen/);

  fireEvent.click(screen.getByRole('button', { name: 'Bot speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'POST')?.[1]?.body as string);
  expect(body.intake).toEqual({ question: 'Welche Beschäftigungsart?', options: ['Vollzeit', 'Teilzeit'], allow_free_text: true, label: null });
  expect(body.blocked_topics).toEqual([{ name: 'Politik', description: null, keywords: ['partei', 'wahlen'] }]);
  expect(body.blocked_topic_reply).toBeNull();
});

it('shows follow-up rewrite as on and suggestions as off by default and sends the explicit changes', async () => {
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bot hinzufügen' }));

  fireEvent.change(screen.getByRole('textbox', { name: /^Bot-ID/ }), { target: { value: 'mit-vorschlaegen' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Anzeigename' }), { target: { value: 'Mit Vorschlägen' } });
  step(/Verhalten/);
  fireEvent.change(screen.getByRole('textbox', { name: 'System-Prompt' }), { target: { value: 'Antworte normal.' } });
  step(/Wissen$/);
  fireEvent.click(screen.getByRole('switch', { name: 'Wissen durchsuchen' }));
  const rewrite = screen.getByRole('switch', { name: /^Folgefragen vor der Suche/ });
  const suggestions = screen.getByRole('switch', { name: /^Nach belegten Antworten Folgefragen vorschlagen/ });
  expect(rewrite.getAttribute('aria-checked')).toBe('true');
  // Unset follows the Runtime default, which is off unless an operator
  // turned it on -- the editor says so instead of claiming "off".
  expect(suggestions.getAttribute('aria-checked')).toBe('false');
  expect(screen.getByText(/Nicht festgelegt: Es gilt der Plattform-Standard \(CHAT_SUGGESTIONS_DEFAULT/)).toBeTruthy();
  fireEvent.click(rewrite);
  fireEvent.click(suggestions);
  expect(suggestions.getAttribute('aria-checked')).toBe('true');
  expect(screen.queryByText(/Nicht festgelegt: Es gilt der Plattform-Standard/)).toBeNull();
  step(/Überprüfen/);

  fireEvent.click(screen.getByRole('button', { name: 'Bot speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'POST')?.[1]?.body as string);
  expect(body.query_rewrite).toBe(false);
  expect(body.config_extras).toEqual({ suggestions: true });
});

it('sends the answer word limit only when set and blocks values outside 30 to 2000', async () => {
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bot hinzufügen' }));

  fireEvent.change(screen.getByRole('textbox', { name: /^Bot-ID/ }), { target: { value: 'kurz-antworten' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Anzeigename' }), { target: { value: 'Kurz antworten' } });
  step(/Verhalten/);
  fireEvent.change(screen.getByRole('textbox', { name: 'System-Prompt' }), { target: { value: 'Antworte normal.' } });
  step(/Wissen$/);
  const words = screen.getByRole('spinbutton', { name: /^Maximale Antwortlänge \(Wörter\)/ });
  // Empty = no limit.
  expect((words as HTMLInputElement).value).toBe('');
  expect(screen.getByText(/Antworten werden nicht abgeschnitten/)).toBeTruthy();
  fireEvent.change(words, { target: { value: '10' } });
  expect(screen.getByText('Die maximale Antwortlänge muss eine ganze Zahl von 30 bis 2000 sein.')).toBeTruthy();
  // The review lists the problem under the Wissen step instead of a bare disabled save button.
  step(/Überprüfen/);
  expect(screen.getByRole('alert').textContent).toContain('Wissen: Die maximale Antwortlänge muss eine ganze Zahl von 30 bis 2000 sein.');
  expect((screen.getByRole('button', { name: 'Bot speichern' }) as HTMLButtonElement).disabled).toBe(true);
  // The step button now carries the amber problem dot, which extends its accessible name.
  step(/Wissen/);
  fireEvent.change(screen.getByRole('spinbutton', { name: /^Maximale Antwortlänge \(Wörter\)/ }), { target: { value: '150' } });
  expect(screen.queryByText('Die maximale Antwortlänge muss eine ganze Zahl von 30 bis 2000 sein.')).toBeNull();
  step(/Überprüfen/);

  fireEvent.click(screen.getByRole('button', { name: 'Bot speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'POST')?.[1]?.body as string);
  expect(body.config_extras).toEqual({ answer_max_words: 150 });
});

it('does not block an n8n bot on an invalid word limit left from the LLM form and drops it on save', async () => {
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bot hinzufügen' }));

  fireEvent.change(screen.getByRole('textbox', { name: /^Bot-ID/ }), { target: { value: 'n8n-kurz' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Anzeigename' }), { target: { value: 'n8n kurz' } });
  step(/Wissen$/);
  fireEvent.change(screen.getByRole('spinbutton', { name: /^Maximale Antwortlänge \(Wörter\)/ }), { target: { value: '10' } });
  step(/Grundlagen/);
  fireEvent.change(screen.getByRole('combobox', { name: 'Bot-Typ' }), { target: { value: 'n8n' } });
  step(/Verhalten/);
  fireEvent.change(screen.getByRole('textbox', { name: /^n8n-Webhook/ }), { target: { value: 'https://n8n.example.com/webhook/service' } });
  step(/Wissen$/);
  expect(screen.queryByRole('spinbutton', { name: /^Maximale Antwortlänge \(Wörter\)/ })).toBeNull();
  step(/Überprüfen/);
  expect(screen.queryByText(/maximale Antwortlänge/)).toBeNull();

  fireEvent.click(screen.getByRole('button', { name: 'Bot speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'POST')?.[1]?.body as string);
  expect(body.kind).toBe('n8n');
  expect(body.config_extras).toEqual({});
});

it('drops the answer word limit from config_extras when the field is cleared', async () => {
  const llmBot = { ...savedBot, kind: 'llm', webhook_url: null, system_prompt: 'Antworte normal.', config_extras: { clarify_max_options: 3, answer_max_words: 200 } };
  json.mockImplementation(async (path, init) => {
    if (init?.method === 'PUT') return llmBot;
    if (path === '/api/v1/auth/admin/bots') return { items: [llmBot] };
    if (path === '/api/v1/auth/admin/teams') return { items: [] };
    if (path === '/api/v1/collections') return { items: [] };
    if (path === '/api/v1/auth/admin/chat-provider/endpoints') return { items: [] };
    throw new Error(`unexpected request: ${path}`);
  });
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Service-Assistent bearbeiten' }));
  step(/Wissen$/);
  const words = screen.getByRole('spinbutton', { name: /^Maximale Antwortlänge \(Wörter\)/ });
  expect((words as HTMLInputElement).value).toBe('200');
  fireEvent.change(words, { target: { value: '' } });
  step(/Überprüfen/);

  fireEvent.click(screen.getByRole('button', { name: 'Bot speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'PUT')).toBe(true));
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'PUT')?.[1]?.body as string);
  expect(body.config_extras).toEqual({ clarify_max_options: 3 });
});

it('keeps config_extras when editing an existing bot', async () => {
  const extras = { clarify_max_options: 3, clarify_question: 'Welches Produkt?' };
  json.mockImplementation(async (path, init) => {
    if (init?.method === 'PUT') return savedBot;
    if (path === '/api/v1/auth/admin/bots') return { items: [{ ...savedBot, kind: 'n8n', config_extras: extras }] };
    if (path === '/api/v1/auth/admin/teams') return { items: [] };
    if (path === '/api/v1/collections') return { items: [] };
    if (path === '/api/v1/auth/admin/chat-provider/endpoints') return { items: [] };
    throw new Error(`unexpected request: ${path}`);
  });
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Service-Assistent bearbeiten' }));
  step(/Überprüfen/);

  fireEvent.click(screen.getByRole('button', { name: 'Bot speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'PUT')).toBe(true));
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'PUT')?.[1]?.body as string);
  expect(body.config_extras).toEqual(extras);
});

it('deletes an existing bot only after confirmation', async () => {
  json.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/bots') return { items: [savedBot] };
    if (path === '/api/v1/auth/admin/teams') return { items: [] };
    if (path === '/api/v1/collections') return { items: [] };
    throw new Error(`unexpected request: ${path}`);
  });
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Weitere Aktionen für Service-Assistent' }));
  fireEvent.click(screen.getByRole('menuitem', { name: 'Service-Assistent löschen' }));
  fireEvent.click(screen.getByRole('button', { name: 'Bot löschen' }));
  await waitFor(() => expect(fetcher).toHaveBeenCalledWith(
    '/api/v1/auth/admin/bots/service-assistent',
    { method: 'DELETE' },
  ));
});

it('allows deleting a bundled Runtime bot after confirmation', async () => {
  json.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/bots') return { items: [{ ...savedBot, source: 'runtime', editable: true }] };
    if (path === '/api/v1/auth/admin/teams') return { items: [] };
    if (path === '/api/v1/collections') return { items: [] };
    throw new Error(`unexpected request: ${path}`);
  });
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Weitere Aktionen für Service-Assistent' }));
  fireEvent.click(screen.getByRole('menuitem', { name: 'Service-Assistent löschen' }));
  fireEvent.click(screen.getByRole('button', { name: 'Bot löschen' }));
  await waitFor(() => expect(fetcher).toHaveBeenCalledWith(
    '/api/v1/auth/admin/bots/service-assistent',
    { method: 'DELETE' },
  ));
});

it('assigns an owner through the person search and shares the bot with everyone', async () => {
  json.mockImplementation(async (path, init) => {
    if (init?.method === 'POST') return savedBot;
    if (path === '/api/v1/auth/admin/bots') return { items: [] };
    if (path === '/api/v1/auth/admin/teams') return { items: [] };
    if (path === '/api/v1/collections') return { items: [] };
    if (typeof path === 'string' && path.startsWith('/api/v1/directory/users')) return { items: [{ id: 'u-ada', username: 'ada', display_name: null, team: null }] };
    throw new Error(`unexpected request: ${path}`);
  });
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bot hinzufügen' }));
  fireEvent.change(screen.getByRole('textbox', { name: /^Bot-ID/ }), { target: { value: 'wissens-bot' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Anzeigename' }), { target: { value: 'Wissens-Bot' } });
  step(/Verhalten/);
  fireEvent.change(screen.getByRole('textbox', { name: 'System-Prompt' }), { target: { value: 'Hilf.' } });
  step(/Freigabe/);
  fireEvent.change(screen.getByRole('searchbox', { name: 'Person suchen' }), { target: { value: 'ada' } });
  fireEvent.click(await screen.findByRole('button', { name: /^ada/ }));
  fireEvent.change(screen.getByRole('combobox', { name: 'Rolle von ada' }), { target: { value: 'owner' } });
  fireEvent.click(screen.getByRole('checkbox', { name: 'Für alle angemeldeten Nutzer freigeben' }));
  step(/Überprüfen/);

  fireEvent.click(screen.getByRole('button', { name: 'Bot speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'POST')?.[1]?.body as string);
  expect(body.public).toBe(true);
  expect(body.grants).toEqual([{ user_id: 'u-ada', role: 'owner' }]);
});

it('warns when Runtime did not load a managed n8n bot', async () => {
  json.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/bots') return { items: [{ ...savedBot, kind: 'n8n', runtime_rejected: true }, { ...savedBot, id: 'ok-bot', name: 'Geladen' }] };
    if (path === '/api/v1/auth/admin/teams') return { items: [] };
    if (path === '/api/v1/collections') return { items: [] };
    throw new Error(`unexpected request: ${path}`);
  });
  render(<BotsTab />);
  expect(await screen.findByText('Nicht im Chat')).toBeTruthy();
  expect(screen.getAllByText('Nicht im Chat')).toHaveLength(1);
  expect(screen.getByRole('status').textContent).toContain('N8N_ALLOWED_BASE_URLS');
});

it('closes the bot actions menu with Escape', async () => {
  json.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/bots') return { items: [savedBot] };
    return { items: [] };
  });
  render(<BotsTab />);
  const trigger = await screen.findByRole('button', { name: 'Weitere Aktionen für Service-Assistent' });
  fireEvent.click(trigger);
  expect(trigger.getAttribute('aria-expanded')).toBe('true');
  fireEvent.keyDown(document, { key: 'Escape' });
  expect(trigger.getAttribute('aria-expanded')).toBe('false');
});

// Document.team holds the team id, so the subagent's team filter
// shows team names but stores the id.
it('stores the team id, not the name, as a subagent team filter', async () => {
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bot hinzufügen' }));
  fireEvent.change(screen.getByRole('textbox', { name: /^Bot-ID/ }), { target: { value: 'agent-bot' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Anzeigename' }), { target: { value: 'Agent Bot' } });
  step(/Verhalten/);
  fireEvent.change(screen.getByRole('textbox', { name: 'System-Prompt' }), { target: { value: 'Antworte anhand der Recherche.' } });
  step(/Subagenten/);
  fireEvent.click(screen.getByRole('switch', { name: /Agentenmodus/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Subagent hinzufügen' }));
  fireEvent.change(screen.getByRole('textbox', { name: 'Name' }), { target: { value: 'IT Support' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Fachlicher Auftrag' }), { target: { value: 'Beantwortet IT-Fragen.' } });
  fireEvent.click(screen.getByRole('checkbox', { name: 'Servicewissen' }));
  fireEvent.change(await screen.findByRole('combobox', { name: /^LLM-Endpunkt des Subagenten/ }), { target: { value: 'tools-llm' } });

  const teamFilter = screen.getByRole('combobox', { name: 'Gruppe (Filter)' });
  expect(within(teamFilter).getByRole('option', { name: 'Service' }).getAttribute('value')).toBe('team-1');
  fireEvent.change(teamFilter, { target: { value: 'team-1' } });

  step(/Überprüfen/);
  fireEvent.click(screen.getByRole('button', { name: 'Bot speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'POST')?.[1]?.body as string);
  expect(body.agent.subagents[0].filters).toEqual({ team: 'team-1' });
});

it('takes several tags with spaces for a subagent filter while typing', async () => {
  render(<BotsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bot hinzufügen' }));
  fireEvent.change(screen.getByRole('textbox', { name: /^Bot-ID/ }), { target: { value: 'agent-bot' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Anzeigename' }), { target: { value: 'Agent Bot' } });
  step(/Verhalten/);
  fireEvent.change(screen.getByRole('textbox', { name: 'System-Prompt' }), { target: { value: 'Antworte anhand der Recherche.' } });
  step(/Subagenten/);
  fireEvent.click(screen.getByRole('switch', { name: /Agentenmodus/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Subagent hinzufügen' }));
  fireEvent.change(screen.getByRole('textbox', { name: 'Name' }), { target: { value: 'IT Support' } });
  fireEvent.change(screen.getByRole('textbox', { name: 'Fachlicher Auftrag' }), { target: { value: 'Beantwortet IT-Fragen.' } });
  fireEvent.click(screen.getByRole('checkbox', { name: 'Servicewissen' }));

  const tags = screen.getByRole('textbox', { name: /^Tags/ }) as HTMLInputElement;
  for (const character of 'home office, reise,') fireEvent.change(tags, { target: { value: tags.value + character } });
  expect(tags.value).toBe('home office, reise,');

  step(/Überprüfen/);
  fireEvent.click(screen.getByRole('button', { name: 'Bot speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'POST')?.[1]?.body as string);
  expect(body.agent.subagents[0].filters).toEqual({ tags: ['home office', 'reise'] });
});
