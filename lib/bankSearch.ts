/** A payout bank as /api/transfers/banks/ returns it. */
export type BankOption = {
  code: string;
  name: string;
  color: string;
  /** Hosted logo image; blank when we have none (the app then shows a monogram). */
  logo?: string;
  /** What people call the bank ("gtb", "guaranty trust"). */
  aliases?: string[];
  short?: string;
};

const fold = (text: string) => text.toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();

/**
 * Banks matching what the customer typed, best first: a name that starts with
 * it, then a word in the name or a nickname that starts with it, then anything
 * containing it. The server's order (popular banks first) is kept within each
 * group. An empty search returns the whole list.
 */
export function searchBanks<T extends BankOption>(banks: T[], typed: string): T[] {
  const q = fold(typed);
  if (!q) return banks;
  const tight = q.replace(/ /g, '');
  const ranked: { bank: T; rank: number; at: number }[] = [];
  banks.forEach((bank, at) => {
    const name = fold(bank.name || '');
    const others = [bank.short || '', ...(bank.aliases || []), bank.code || ''].map(fold).filter(Boolean);
    let rank = -1;
    if (name.startsWith(q) || name.replace(/ /g, '').startsWith(tight)) rank = 0;
    else if (name.split(' ').some((word) => word.startsWith(q)) || others.some((o) => o.startsWith(q) || o.replace(/ /g, '').startsWith(tight))) rank = 1;
    else if (name.includes(q) || others.some((o) => o.includes(q))) rank = 2;
    if (rank >= 0) ranked.push({ bank, rank, at });
  });
  return ranked.sort((a, b) => a.rank - b.rank || a.at - b.at).map((r) => r.bank);
}
