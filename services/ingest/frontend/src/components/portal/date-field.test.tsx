// @vitest-environment jsdom
import { useState } from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { DateField, formatDateText, parseDateText } from './date-field';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('parseDateText', () => {
  it('reads day-first and ISO dates and rejects days that do not exist', () => {
    expect(parseDateText('01.11.2026')).toBe('2026-11-01');
    expect(parseDateText(' 1.2.2027 ')).toBe('2027-02-01');
    expect(parseDateText('29/02/2028')).toBe('2028-02-29');
    expect(parseDateText('2026-11-01')).toBe('2026-11-01');
    expect(parseDateText('')).toBe('');
    expect(parseDateText('31.02.2027')).toBeNull();
    expect(parseDateText('29.02.2027')).toBeNull();
    expect(parseDateText('11/2026')).toBeNull();
    expect(parseDateText('morgen')).toBeNull();
  });

  it('formats an ISO day with the locale separator', () => {
    expect(formatDateText('2026-11-01', '.')).toBe('01.11.2026');
    expect(formatDateText('2026-11-01', '/')).toBe('01/11/2026');
    expect(formatDateText('', '.')).toBe('');
  });
});

function Harness({ initial = '', onChange }: { initial?: string; onChange?: (value: string) => void }) {
  const [value, setValue] = useState(initial);
  return <>
    <DateField label="Nächste Prüfung am" value={value} onChange={next => { setValue(next); onChange?.(next); }} />
    <output data-testid="value">{value}</output>
    <button type="button" onClick={() => setValue('2030-01-15')}>extern</button>
  </>;
}

const input = () => screen.getByLabelText('Nächste Prüfung am') as HTMLInputElement;
const flushFrames = () => act(async () => { await new Promise(resolve => requestAnimationFrame(() => resolve(null))); });

describe('DateField', () => {
  it('passes typed dates on as ISO days and flags text that is no date after leaving the field', () => {
    const onChange = vi.fn();
    render(<Harness onChange={onChange} />);
    expect(input().placeholder).toBe('TT.MM.JJJJ');

    fireEvent.change(input(), { target: { value: '5.3.2027' } });
    expect(onChange).toHaveBeenLastCalledWith('2027-03-05');
    expect(input().value).toBe('5.3.2027'); // not rewritten while typing
    fireEvent.blur(input());
    expect(input().value).toBe('05.03.2027');
    expect(input().getAttribute('aria-invalid')).toBeNull();

    fireEvent.change(input(), { target: { value: '31.02.2027' } });
    expect(onChange).toHaveBeenLastCalledWith('');
    expect(screen.queryByText(/Kein gültiges Datum/)).toBeNull(); // not while typing
    fireEvent.blur(input());
    expect(input().value).toBe('31.02.2027'); // the typed text is kept for correction
    expect(input().getAttribute('aria-invalid')).toBe('true');
    expect(screen.getByText('Kein gültiges Datum. Bitte im Format TT.MM.JJJJ eingeben.').id).toBe(input().getAttribute('aria-describedby'));
  });

  it('shows a value set from outside', () => {
    render(<Harness initial="2026-11-01" />);
    expect(input().value).toBe('01.11.2026');
    fireEvent.click(screen.getByRole('button', { name: 'extern' }));
    expect(input().value).toBe('15.01.2030');
  });

  it('opens a calendar on the chosen month and picks a day', async () => {
    render(<Harness initial="2026-12-08" />);
    const toggle = screen.getByRole('button', { name: 'Kalender öffnen' });
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    const grid = screen.getByRole('grid');
    expect(grid.getAttribute('aria-label')).toBe('Dezember 2026');
    // Monday-first weeks: 30.11. leads the first row.
    expect(screen.getAllByRole('gridcell')[0].textContent).toBe('30');
    const selected = screen.getByRole('button', { name: 'Dienstag, 8. Dezember 2026' });
    expect(selected.tabIndex).toBe(0);
    expect(selected.closest('[role="gridcell"]')!.getAttribute('aria-selected')).toBe('true');
    await flushFrames();
    expect(document.activeElement).toBe(selected);

    fireEvent.click(screen.getByRole('button', { name: 'Montag, 21. Dezember 2026' }));
    expect(screen.getByTestId('value').textContent).toBe('2026-12-21');
    expect(input().value).toBe('21.12.2026');
    expect(screen.queryByRole('grid')).toBeNull();
    expect(document.activeElement).toBe(toggle);
  });

  it('moves through days and months with the keyboard and closes on Escape', async () => {
    render(<Harness initial="2027-01-31" />);
    fireEvent.click(screen.getByRole('button', { name: 'Kalender öffnen' }));
    const grid = screen.getByRole('grid');
    await flushFrames();

    fireEvent.keyDown(document.activeElement!, { key: 'ArrowRight' });
    expect(screen.getByRole('grid').getAttribute('aria-label')).toBe('Februar 2027');
    await flushFrames();
    expect((document.activeElement as HTMLElement).getAttribute('data-day')).toBe('2027-02-01');

    fireEvent.keyDown(document.activeElement!, { key: 'ArrowUp' });
    await flushFrames();
    expect((document.activeElement as HTMLElement).getAttribute('data-day')).toBe('2027-01-25');

    // 31.01. + one month is clamped to the last day of February.
    fireEvent.keyDown(document.activeElement!, { key: 'End' });
    await flushFrames();
    expect((document.activeElement as HTMLElement).getAttribute('data-day')).toBe('2027-01-31');
    fireEvent.keyDown(document.activeElement!, { key: 'PageDown' });
    await flushFrames();
    expect((document.activeElement as HTMLElement).getAttribute('data-day')).toBe('2027-02-28');
    fireEvent.keyDown(document.activeElement!, { key: 'PageUp', shiftKey: true });
    await flushFrames();
    expect((document.activeElement as HTMLElement).getAttribute('data-day')).toBe('2026-02-28');

    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    expect(screen.queryByRole('grid')).toBeNull();
    expect(grid.isConnected).toBe(false);
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Kalender öffnen' }));
    expect(screen.getByTestId('value').textContent).toBe('2027-01-31'); // moving is not choosing
  });

  it('browses months with the arrow buttons and picks today', () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date(2026, 11, 8, 12));
    render(<Harness />);
    fireEvent.click(screen.getByRole('button', { name: 'Kalender öffnen' }));
    expect(screen.getByRole('grid').getAttribute('aria-label')).toBe('Dezember 2026');
    expect(screen.getByRole('button', { name: 'Dienstag, 8. Dezember 2026' }).getAttribute('aria-current')).toBe('date');
    fireEvent.click(screen.getByRole('button', { name: 'Nächster Monat' }));
    expect(screen.getByRole('grid').getAttribute('aria-label')).toBe('Januar 2027');
    fireEvent.click(screen.getByRole('button', { name: 'Vorheriger Monat' }));
    fireEvent.click(screen.getByRole('button', { name: 'Vorheriger Monat' }));
    expect(screen.getByRole('grid').getAttribute('aria-label')).toBe('November 2026');
    fireEvent.click(screen.getByRole('button', { name: 'Heute' }));
    expect(screen.getByTestId('value').textContent).toBe('2026-12-08');
  });

  it('closes the calendar when the field gets disabled and keeps it closed afterwards', () => {
    const { rerender } = render(<DateField label="Nächste Prüfung am" value="2026-12-08" onChange={() => {}} />);
    fireEvent.click(screen.getByRole('button', { name: 'Kalender öffnen' }));
    expect(screen.getByRole('grid')).toBeTruthy();
    rerender(<DateField label="Nächste Prüfung am" value="2026-12-08" onChange={() => {}} disabled />);
    expect(screen.queryByRole('grid')).toBeNull();
    rerender(<DateField label="Nächste Prüfung am" value="2027-11-01" onChange={() => {}} />);
    expect(screen.queryByRole('grid')).toBeNull();
    expect(screen.getByRole('button', { name: 'Kalender öffnen' }).getAttribute('aria-expanded')).toBe('false');
  });
});
