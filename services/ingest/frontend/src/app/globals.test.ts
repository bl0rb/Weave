// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { afterEach, expect, it } from 'vitest';

afterEach(() => { document.head.innerHTML = ''; document.body.innerHTML = ''; });

it('keeps room for the chevron on every styled select', () => {
  const style = document.createElement('style');
  style.textContent = readFileSync(path.join(__dirname, 'globals.css'), 'utf8');
  document.head.append(style);
  document.body.innerHTML = '<select class="ui-control"></select><div class="portal-page"><select></select><select class="ui-control"></select></div><input class="ui-control">';
  expect([...document.querySelectorAll('select')].map(select => getComputedStyle(select).paddingRight)).toEqual(['36px', '36px', '36px']);
  expect(getComputedStyle(document.querySelector('input')!).paddingRight).toBe('12px');
});
