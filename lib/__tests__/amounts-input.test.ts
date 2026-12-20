import { normalizeAmountInput, normalizeWholeNairaInput } from '../amounts';

it.each([
  ['1,000.50', '1000.50'], [' 1250.75 ', '1250.75'], ['00050', '50'],
  ['1,234,567.89', '1234567.89'], ['.5', '0.5'], ['12.', '12.'], ['.', '0.'], ['', ''],
])('preserves the monetary value of %s', (input, expected) => {
  expect(normalizeAmountInput(input)).toBe(expected);
});

it.each(['-500', '+500', '1e3', '1.2.3', '12.345', '1,00', '12,34.56', 'NaN', 'Infinity', '₦100', '100abc', '1 000'])
('rejects ambiguous input %s instead of inventing an amount', (input) => {
  expect(normalizeAmountInput(input)).toBeNull();
});

it.each([
  ['5,000.00', '5000'], ['5000', '5000'], ['75,000', '75000'], ['12.', '12'], ['', ''],
])('reads whole naira %s as written', (input, expected) => {
  expect(normalizeWholeNairaInput(input)).toBe(expected);
});

it.each(['5000.50', '1,00', '-500', '1e3', '₦100'])
('refuses %s for a whole-naira field rather than changing it', (input) => {
  expect(normalizeWholeNairaInput(input)).toBeNull();
});
