'use client';

import { useId, useMemo, useRef, useState, type KeyboardEvent } from 'react';
import { CalendarDays, ChevronLeft, ChevronRight } from 'lucide-react';
import { INTL_LOCALE } from '@/i18n/config';
import { useI18n } from '@/i18n/provider';

/*
 * A date field in the portal's own size: the native <input type="date"> takes
 * the label's 13px font, sits top-aligned in Safari and opens a browser-drawn
 * calendar no stylesheet can enlarge. This one is a text field for typing
 * (TT.MM.JJJJ / DD/MM/YYYY; ISO is accepted as well) plus a calendar drawn in
 * the page flow, so it is never clipped by a scrolling side panel.
 *
 * The value stays an ISO day ('YYYY-MM-DD', '' for none), as with the native
 * input. Calendar days are plain dates: all arithmetic runs in UTC.
 */

const ISO = /^(\d{4})-(\d{2})-(\d{2})$/;
const DAY_FIRST = /^(\d{1,2})[./-](\d{1,2})[./-](\d{4})$/;

function utcDate(year: number, month: number, day: number): Date | null {
  const date = new Date(Date.UTC(year, month, day));
  // Date.UTC rolls 31.02. over into March: such a day does not exist.
  return date.getUTCFullYear() === year && date.getUTCMonth() === month && date.getUTCDate() === day ? date : null;
}

function toIso(date: Date): string {
  return date.toISOString().slice(0, 10);
}

function fromIso(value: string): Date | null {
  const match = ISO.exec(value);
  return match ? utcDate(Number(match[1]), Number(match[2]) - 1, Number(match[3])) : null;
}

/** The ISO day a typed text means, '' for an empty field, null when it is no date. */
export function parseDateText(text: string): string | null {
  const trimmed = text.trim();
  if (!trimmed) return '';
  const iso = fromIso(trimmed);
  if (iso) return toIso(iso);
  const match = DAY_FIRST.exec(trimmed);
  if (!match) return null;
  const date = utcDate(Number(match[3]), Number(match[2]) - 1, Number(match[1]));
  return date ? toIso(date) : null;
}

/** An ISO day as typed in this locale: 01.11.2026 (de) or 01/11/2026 (en). */
export function formatDateText(value: string, separator: string): string {
  const match = ISO.exec(value);
  return match ? [match[3], match[2], match[1]].join(separator) : '';
}

function addDays(date: Date, days: number): Date {
  return new Date(date.getTime() + days * 86_400_000);
}

/** The same day in another month, clamped to that month's last day (31.01. + 1 month = 28./29.02.). */
function addMonths(date: Date, months: number): Date {
  const first = new Date(Date.UTC(date.getUTCFullYear(), date.getUTCMonth() + months, 1));
  const last = new Date(Date.UTC(first.getUTCFullYear(), first.getUTCMonth() + 1, 0)).getUTCDate();
  return new Date(Date.UTC(first.getUTCFullYear(), first.getUTCMonth(), Math.min(date.getUTCDate(), last)));
}

/** Monday = 0 … Sunday = 6 (both portal locales start the week on Monday). */
function weekday(date: Date): number {
  return (date.getUTCDay() + 6) % 7;
}

function localToday(): Date {
  const now = new Date();
  return new Date(Date.UTC(now.getFullYear(), now.getMonth(), now.getDate()));
}

export function DateField({ label, value, onChange, disabled = false }: {
  label: string;
  /** ISO day ('YYYY-MM-DD') or '' for none. */
  value: string;
  /** Called with the ISO day, or '' while the field is empty or holds no valid date. */
  onChange: (value: string) => void;
  disabled?: boolean;
}) {
  const { t, locale } = useI18n();
  const intlLocale = INTL_LOCALE[locale];
  const separator = locale === 'de' ? '.' : '/';
  const id = useId();
  const inputId = `${id}-input`;
  const calendarId = `${id}-calendar`;
  const errorId = `${id}-error`;
  const toggleRef = useRef<HTMLButtonElement>(null);
  const gridRef = useRef<HTMLDivElement>(null);

  const [text, setText] = useState(() => formatDateText(value, separator));
  const [touched, setTouched] = useState(false);
  const [open, setOpen] = useState(false);
  const [focusDay, setFocusDay] = useState<Date>(() => fromIso(value) ?? localToday());

  // A new value from outside (saved, confirmed, cleared) replaces the text,
  // unless the text already means that value (typing in progress).
  const [syncedValue, setSyncedValue] = useState(value);
  const [syncedSeparator, setSyncedSeparator] = useState(separator);
  if (value !== syncedValue || separator !== syncedSeparator) {
    setSyncedValue(value);
    setSyncedSeparator(separator);
    if ((parseDateText(text) ?? '') !== value || separator !== syncedSeparator) {
      setText(formatDateText(value, separator));
      setTouched(false);
    }
  }

  // A busy parent disables the field: close the calendar instead of hiding it until later.
  if (disabled && open) setOpen(false);

  const invalid = touched && parseDateText(text) === null;
  const selected = fromIso(value);
  const today = localToday();

  const formats = useMemo(() => ({
    month: new Intl.DateTimeFormat(intlLocale, { month: 'long', year: 'numeric', timeZone: 'UTC' }),
    weekdayShort: new Intl.DateTimeFormat(intlLocale, { weekday: 'short', timeZone: 'UTC' }),
    weekdayLong: new Intl.DateTimeFormat(intlLocale, { weekday: 'long', timeZone: 'UTC' }),
    full: new Intl.DateTimeFormat(intlLocale, { dateStyle: 'full', timeZone: 'UTC' }),
  }), [intlLocale]);

  // 2024-01-01 was a Monday.
  const weekdays = Array.from({ length: 7 }, (_, index) => new Date(Date.UTC(2024, 0, 1 + index)));
  const monthStart = new Date(Date.UTC(focusDay.getUTCFullYear(), focusDay.getUTCMonth(), 1));
  const gridStart = addDays(monthStart, -weekday(monthStart));
  const daysInMonth = new Date(Date.UTC(focusDay.getUTCFullYear(), focusDay.getUTCMonth() + 1, 0)).getUTCDate();
  const weeks = Math.ceil((weekday(monthStart) + daysInMonth) / 7);
  const days = Array.from({ length: weeks * 7 }, (_, index) => addDays(gridStart, index));

  function type(next: string) {
    setText(next);
    // The error waits until the field is left again, not mid-correction.
    setTouched(false);
    onChange(parseDateText(next) ?? '');
  }

  function commitText() {
    setTouched(true);
    const parsed = parseDateText(text);
    if (parsed) setText(formatDateText(parsed, separator));
  }

  function toggle() {
    if (open) {
      setOpen(false);
      return;
    }
    setOpen(true);
    // Keyboard users land on the chosen (or today's) day, as in a native picker.
    moveFocus(fromIso(parseDateText(text) || value) ?? localToday());
  }

  function close() {
    setOpen(false);
    toggleRef.current?.focus();
  }

  function moveFocus(day: Date) {
    setFocusDay(day);
    // The button for the new day renders with tabIndex 0 on the next paint.
    requestAnimationFrame(() => gridRef.current?.querySelector<HTMLButtonElement>(`[data-day="${toIso(day)}"]`)?.focus());
  }

  /** Month buttons keep keyboard focus in the grid when it was there (Safari never focuses a clicked button). */
  function shiftMonth(months: number) {
    const day = addMonths(focusDay, months);
    if (gridRef.current?.contains(document.activeElement)) moveFocus(day);
    else setFocusDay(day);
  }

  function choose(day: Date) {
    const iso = toIso(day);
    setText(formatDateText(iso, separator));
    setTouched(false);
    onChange(iso);
    close();
  }

  function onGridKey(event: KeyboardEvent<HTMLDivElement>) {
    const moves: Record<string, () => Date> = {
      ArrowLeft: () => addDays(focusDay, -1),
      ArrowRight: () => addDays(focusDay, 1),
      ArrowUp: () => addDays(focusDay, -7),
      ArrowDown: () => addDays(focusDay, 7),
      Home: () => addDays(focusDay, -weekday(focusDay)),
      End: () => addDays(focusDay, 6 - weekday(focusDay)),
      PageUp: () => addMonths(focusDay, event.shiftKey ? -12 : -1),
      PageDown: () => addMonths(focusDay, event.shiftKey ? 12 : 1),
    };
    const move = moves[event.key];
    if (!move) return;
    event.preventDefault();
    moveFocus(move());
  }

  return <div className="portal-date-field">
    <label htmlFor={inputId}>{label}</label>
    <div className="portal-date-field-control">
      <input
        id={inputId}
        type="text"
        autoComplete="off"
        spellCheck={false}
        placeholder={t('portal.dateField.placeholder')}
        value={text}
        disabled={disabled}
        aria-invalid={invalid || undefined}
        aria-describedby={invalid ? errorId : undefined}
        onChange={event => type(event.target.value)}
        onBlur={commitText}
        onKeyDown={event => {
          if (event.key === 'Enter') { event.preventDefault(); commitText(); }
          if (event.key === 'ArrowDown' && event.altKey) { event.preventDefault(); toggle(); }
        }}
      />
      <button
        ref={toggleRef}
        type="button"
        className="portal-date-field-toggle"
        disabled={disabled}
        aria-label={t('portal.dateField.openCalendar')}
        aria-expanded={open}
        aria-controls={open ? calendarId : undefined}
        onClick={toggle}
      ><CalendarDays size={20} aria-hidden="true" /></button>
    </div>
    {invalid && <small id={errorId} className="portal-field-error" role="alert">{t('portal.dateField.invalid', { format: t('portal.dateField.placeholder') })}</small>}
    {open && !disabled && <div
      id={calendarId}
      className="portal-date-calendar"
      role="group"
      aria-label={t('portal.dateField.calendar')}
      onKeyDown={event => { if (event.key === 'Escape') { event.preventDefault(); close(); } }}
    >
      <div className="portal-date-calendar-head">
        <button type="button" aria-label={t('portal.dateField.previousMonth')} onMouseDown={event => event.preventDefault()} onClick={() => shiftMonth(-1)}><ChevronLeft size={20} aria-hidden="true" /></button>
        <strong aria-live="polite">{formats.month.format(monthStart)}</strong>
        <button type="button" aria-label={t('portal.dateField.nextMonth')} onMouseDown={event => event.preventDefault()} onClick={() => shiftMonth(1)}><ChevronRight size={20} aria-hidden="true" /></button>
      </div>
      <div ref={gridRef} role="grid" aria-label={formats.month.format(monthStart)} onKeyDown={onGridKey}>
        <div role="row" className="portal-date-calendar-row">
          {weekdays.map(day => <span key={day.getTime()} role="columnheader" aria-label={formats.weekdayLong.format(day)}>{formats.weekdayShort.format(day).replace('.', '')}</span>)}
        </div>
        {Array.from({ length: weeks }, (_, week) => <div key={week} role="row" className="portal-date-calendar-row">
          {days.slice(week * 7, week * 7 + 7).map(day => {
            const iso = toIso(day);
            const outside = day.getUTCMonth() !== focusDay.getUTCMonth();
            const isSelected = selected !== null && iso === toIso(selected);
            return <span key={iso} role="gridcell" aria-selected={isSelected}>
              <button
                type="button"
                data-day={iso}
                tabIndex={iso === toIso(focusDay) ? 0 : -1}
                className={['portal-date-day', outside && 'is-outside', isSelected && 'is-selected', iso === toIso(today) && 'is-today'].filter(Boolean).join(' ')}
                aria-label={formats.full.format(day)}
                aria-current={iso === toIso(today) ? 'date' : undefined}
                onClick={() => choose(day)}
              >{day.getUTCDate()}</button>
            </span>;
          })}
        </div>)}
      </div>
      <div className="portal-date-calendar-foot">
        <button type="button" onClick={() => choose(today)}>{t('portal.dateField.today')}</button>
      </div>
    </div>}
  </div>;
}
