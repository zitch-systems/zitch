import { searchBanks } from '../bankSearch';

const banks = [
  { code: 'access', name: 'Access Bank', color: '#000', aliases: ['access', 'diamond'] },
  { code: 'gtb', name: 'GTBank', color: '#000', short: 'GTB', aliases: ['guaranty trust', 'gt bank'] },
  { code: 'firstbank', name: 'First Bank', color: '#000', aliases: ['fbn'] },
  { code: 'fcmb', name: 'FCMB', color: '#000', aliases: ['first city monument bank'] },
  { code: 'opay', name: 'OPay', color: '#000', aliases: ['paycom'] },
  { code: 'stanbic', name: 'Stanbic IBTC', color: '#000' },
];
const names = (typed: string) => searchBanks(banks, typed).map((b) => b.name);

describe('searchBanks', () => {
  it('returns every bank, in the given order, for an empty search', () => {
    expect(searchBanks(banks, '  ')).toBe(banks);
  });

  it('puts names that start with the text first', () => {
    expect(names('fi')).toEqual(['First Bank', 'FCMB']);
    expect(names('op')).toEqual(['OPay']);
  });

  it('finds a bank by a later word, a nickname or its short name', () => {
    expect(names('ibtc')).toEqual(['Stanbic IBTC']);
    expect(names('guaranty')).toEqual(['GTBank']);
    expect(names('paycom')).toEqual(['OPay']);
    expect(names('diamond')).toEqual(['Access Bank']);
  });

  it('ignores case, spaces and punctuation', () => {
    expect(names('GT BANK')).toEqual(['GTBank']);
    expect(names('gtbank')).toEqual(['GTBank']);
    expect(names('o-pay')).toEqual(['OPay']);
  });

  it('returns nothing when no bank matches', () => {
    expect(names('zzz')).toEqual([]);
  });
});
