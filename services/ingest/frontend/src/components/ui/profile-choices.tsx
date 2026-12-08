'use client';

import { useId, type ReactNode, type Ref } from 'react';
import { ScanText, SlidersHorizontal, Sparkles } from 'lucide-react';
import type { MessageKey } from '@/i18n/messages';
import { useI18n } from '@/i18n/provider';

type Choice = { value: string; label: string; description?: string; kind?: string };

const GROUPS = [
  { kind: 'ocr', label: 'portal.reprocess.ocrGroup', Icon: ScanText },
  { kind: 'vl', label: 'portal.reprocess.vlGroup', Icon: Sparkles },
  { kind: 'advanced', label: 'portal.reprocess.advancedGroup', Icon: SlidersHorizontal },
] as const satisfies readonly { kind: string; label: MessageKey; Icon: typeof ScanText }[];
// Raw server profiles (admin settings, rerun dialogs) carry 'ocr', 'vl' or nothing.
const groupOf = (choice: Choice) => choice.kind === 'vl' || choice.kind === 'advanced' ? choice.kind : 'ocr';

/**
 * Processing profiles as selection cards, grouped like the old optgroups (a heading only
 * when there is more than one group). One profile (radios) or, with `multiple`, several
 * (checkboxes; `max` locks the rest once reached).
 */
export function ProfileChoices({ profiles, selected, onToggle, label, name, multiple = false, max, required, disabled, describedBy, firstRef }: {
  profiles: readonly Choice[];
  selected: readonly string[];
  onToggle: (value: string) => void;
  label: ReactNode;
  name: string;
  multiple?: boolean;
  max?: number;
  required?: boolean;
  disabled?: boolean;
  describedBy?: string;
  /** The first card's input, e.g. to focus the choice when a dialog opens. */
  firstRef?: Ref<HTMLInputElement>;
}) {
  const { t } = useI18n();
  const labelId = useId();
  const groups = GROUPS.filter(group => profiles.some(profile => groupOf(profile) === group.kind));
  const full = multiple && max !== undefined && selected.length >= max;
  const first = profiles.find(profile => groupOf(profile) === groups[0]?.kind)?.value;
  return <div role={multiple ? 'group' : 'radiogroup'} aria-labelledby={labelId} aria-describedby={describedBy} className="profile-choices">
    <p id={labelId} className="profile-choices-label">{label}</p>
    {groups.map(group => <div key={group.kind}>
      {groups.length > 1 && <h3 className="profile-choices-group">{t(group.label)}</h3>}
      <div className="choice-cards">{profiles.filter(profile => groupOf(profile) === group.kind).map(profile => {
        const checked = selected.includes(profile.value);
        return <label key={profile.value} className={checked ? 'selected' : ''}>
          <input type={multiple ? 'checkbox' : 'radio'} name={name} value={profile.value} checked={checked}
            required={required && !multiple} disabled={disabled || (full && !checked)}
            ref={profile.value === first ? firstRef : undefined} onChange={() => onToggle(profile.value)} />
          <group.Icon size={22} aria-hidden="true" />
          <span><strong>{profile.label}</strong>{profile.description && <small>{profile.description}</small>}</span>
        </label>;
      })}</div>
    </div>)}
  </div>;
}
