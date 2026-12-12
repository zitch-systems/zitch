import React from 'react';
import renderer, { act } from 'react-test-renderer';
import { recentsService } from '@/lib/services/bills';
import { useBillRecents, loadBillRecents, shortDate, groupPhone, networkForPhone } from '@/lib/recents';

jest.mock('@/lib/services/bills', () => ({ recentsService: { get: jest.fn() } }));
let mockGeneration = 0;
jest.mock('@/lib/secureStore', () => ({ getSessionGeneration: () => mockGeneration }));

describe('bill recents helpers', () => {
  it('dates a recent payment as "12 Nov", with the year only when it is not this year', () => {
    const now = new Date('2026-11-15T12:00:00Z');
    expect(shortDate('2026-11-12T09:14:00+01:00', now)).toBe('12 Nov');
    expect(shortDate('2025-10-28T09:14:00+01:00', now)).toBe('28 Oct 2025');
    expect(shortDate('not a date', now)).toBe('');
  });

  it('groups an 11-digit number for display and leaves anything else alone', () => {
    expect(groupPhone('08012345678')).toBe('0801 234 5678');
    expect(groupPhone('0801234')).toBe('0801234');
  });

  it('suggests the network from the prefix, or nothing when it cannot tell', () => {
    expect(networkForPhone('08031234567')).toBe('1');
    expect(networkForPhone('+2348051234567')).toBe('2');
    expect(networkForPhone('08021234567')).toBe('3');
    expect(networkForPhone('08091234567')).toBe('4');
    expect(networkForPhone('0801')).toBe('');
    expect(networkForPhone('08')).toBe('');
  });
});

it('keeps the refreshed recipient when an older request finishes last', async () => {
  const get = jest.mocked(recentsService.get);
  let finish!: (result: Awaited<ReturnType<typeof get>>) => void;
  get.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
  const initial = loadBillRecents();
  const phones = [{ phone: '08031234567', network: '3', last_used: '2026-12-12' }];
  get.mockResolvedValueOnce({ success: true, phones });
  await loadBillRecents(true);
  finish({ success: true, phones: [] });
  expect((await initial).phones).toEqual(phones);
  expect((await loadBillRecents()).phones).toEqual(phones);
});

it('hides the previous account’s phone list before the next account finishes loading', async () => {
  mockGeneration++;
  const get = jest.mocked(recentsService.get);
  get.mockResolvedValueOnce({ success: true, phones: [{ phone: '08031234567', network: '1', last_used: '' }] });
  const visible: string[] = [];
  const Screen = () => {
    visible.push(useBillRecents().phones[0]?.phone ?? '');
    return null;
  };
  let tree!: renderer.ReactTestRenderer;
  await act(async () => { tree = renderer.create(React.createElement(Screen)); });
  expect(visible.at(-1)).toBe('08031234567');
  visible.length = 0;
  mockGeneration++;
  get.mockReturnValueOnce(new Promise(() => {}));
  await act(async () => { tree.update(React.createElement(Screen)); });
  expect(visible).toEqual(['']);
  act(() => tree.unmount());
});
