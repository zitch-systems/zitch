import React from 'react';
import renderer, { act } from 'react-test-renderer';
import { PinPad } from '@/components/design/ui';

jest.mock('@/lib/biometrics', () => ({
  isBiometricTxnEnabled: jest.fn(async () => false),
  isBiometricAvailable: jest.fn(async () => false),
  biometricLabel: jest.fn(async () => null),
  setBiometricTxnEnabled: jest.fn(async () => undefined),
}));
jest.mock('@/lib/secureStore', () => ({
  getTransactionPin: jest.fn(async () => null),
  hasTransactionPin: jest.fn(async () => false),
  clearTransactionPin: jest.fn(async () => undefined),
}));
jest.mock('@/components/design/ZIcon', () => () => null);
jest.mock('@/components/design/Loading', () => ({ Loading: () => null, LoadingMark: () => null }));
jest.mock('@/lib/theme', () => ({
  useTheme: () => ({
    c: { brand: '#090', surface: '#fff', surface3: '#eee', line: '#ddd', ink1: '#111', ink3: '#333', red: '#f00' },
    theme: 'light',
  }),
  font: { bold: 'bold', medium: 'medium', regular: 'regular', semibold: 'semibold' },
  radius: { pill: 99 },
  ICON_COLORS: {},
  iconTint: (value: string) => value,
}));

describe('PinPad submission guard', () => {
  beforeEach(() => {
    jest.useFakeTimers();
    jest.clearAllMocks();
    require('@/lib/biometrics').isBiometricTxnEnabled.mockResolvedValue(false);
    require('@/lib/biometrics').isBiometricAvailable.mockResolvedValue(false);
    require('@/lib/biometrics').biometricLabel.mockResolvedValue(null);
    require('@/lib/secureStore').hasTransactionPin.mockResolvedValue(false);
    require('@/lib/secureStore').getTransactionPin.mockResolvedValue(null);
  });
  afterEach(() => jest.useRealTimers());

  it('fires once when the final digit is tapped twice before busy renders', async () => {
    const onComplete = jest.fn();
    let tree!: renderer.ReactTestRenderer;
    await act(async () => {
      tree = renderer.create(<PinPad onComplete={onComplete} autoBiometric={false} />);
      await Promise.resolve();
    });

    for (const digit of ['1', '2', '3', '4', '5']) {
      await act(async () => { tree.root.findByProps({ accessibilityLabel: `Digit ${digit}` }).props.onPress(); });
    }
    await act(async () => {
      const six = tree.root.findByProps({ accessibilityLabel: 'Digit 6' });
      six.props.onPress();
      six.props.onPress();
      jest.advanceTimersByTime(150);
    });

    expect(onComplete).toHaveBeenCalledTimes(1);
    expect(onComplete).toHaveBeenCalledWith('123456', false);
  });

  it('does not submit after the PIN pad is dismissed during its completion delay', async () => {
    const onComplete = jest.fn();
    let tree!: renderer.ReactTestRenderer;
    await act(async () => {
      tree = renderer.create(<PinPad onComplete={onComplete} autoBiometric={false} />);
      await Promise.resolve();
    });

    for (const digit of ['1', '2', '3', '4', '5', '6']) {
      await act(async () => { tree.root.findByProps({ accessibilityLabel: `Digit ${digit}` }).props.onPress(); });
    }
    act(() => tree.unmount());
    act(() => { jest.advanceTimersByTime(150); });

    expect(onComplete).not.toHaveBeenCalled();
  });

  it('cancels a completed PIN when the user deletes before dispatch', async () => {
    const onComplete = jest.fn();
    let tree!: renderer.ReactTestRenderer;
    await act(async () => {
      tree = renderer.create(<PinPad onComplete={onComplete} autoBiometric={false} />);
      await Promise.resolve();
    });

    for (const digit of ['1', '2', '3', '4', '5', '6']) {
      await act(async () => { tree.root.findByProps({ accessibilityLabel: `Digit ${digit}` }).props.onPress(); });
    }
    await act(async () => {
      tree.root.findByProps({ accessibilityLabel: 'Delete digit' }).props.onPress();
      jest.advanceTimersByTime(150);
    });

    expect(onComplete).not.toHaveBeenCalled();
  });
  it('ignores biometric approval that finishes after the sheet is dismissed', async () => {
    const bio = require('@/lib/biometrics');
    const store = require('@/lib/secureStore');
    bio.isBiometricTxnEnabled.mockResolvedValue(true);
    bio.isBiometricAvailable.mockResolvedValue(true);
    bio.biometricLabel.mockResolvedValue('fingerprint');
    store.hasTransactionPin.mockResolvedValue(true);
    let finish!: (pin: string) => void;
    store.getTransactionPin.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
    const onComplete = jest.fn();
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<PinPad onComplete={onComplete} />); });
    expect(store.getTransactionPin).toHaveBeenCalledTimes(1);
    act(() => tree.unmount());
    await act(async () => { finish('654321'); });
    expect(onComplete).not.toHaveBeenCalled();
  });

  it('forgets a cached PIN the server refuses, instead of re-sending it on every scan', async () => {
    const bio = require('@/lib/biometrics');
    const store = require('@/lib/secureStore');
    bio.isBiometricTxnEnabled.mockResolvedValue(true);
    bio.isBiometricAvailable.mockResolvedValue(true);
    bio.biometricLabel.mockResolvedValue('fingerprint');
    store.hasTransactionPin.mockResolvedValue(true);
    store.getTransactionPin.mockResolvedValue('654321');
    const onComplete = jest.fn();
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<PinPad onComplete={onComplete} />); });
    expect(onComplete).toHaveBeenCalledWith('654321', true);
    await act(async () => {
      tree.update(<PinPad onComplete={onComplete} error="Incorrect transaction PIN. 4 attempt(s) left" />);
    });
    expect(store.clearTransactionPin).toHaveBeenCalledTimes(1);
    expect(bio.setBiometricTxnEnabled).toHaveBeenCalledWith(false);
    // Back on the keypad: a typed PIN still goes through.
    for (const digit of ['1', '2', '3', '4', '5', '6']) {
      await act(async () => { tree.root.findByProps({ accessibilityLabel: `Digit ${digit}` }).props.onPress(); });
    }
    act(() => { jest.advanceTimersByTime(150); });
    expect(onComplete).toHaveBeenLastCalledWith('123456', false);
    act(() => tree.unmount());
  });

  it('takes a typed PIN after a fingerprint attempt that ended with no error on the pad', async () => {
    // A dropped connection is reported in a toast, and the same refusal twice
    // leaves the error text unchanged. Neither changed `error`, which was the
    // only thing that released the pad after a scan: every key stayed dead
    // until the sheet was closed and reopened.
    const bio = require('@/lib/biometrics');
    const store = require('@/lib/secureStore');
    bio.isBiometricTxnEnabled.mockResolvedValue(true);
    bio.isBiometricAvailable.mockResolvedValue(true);
    bio.biometricLabel.mockResolvedValue('fingerprint');
    store.hasTransactionPin.mockResolvedValue(true);
    store.getTransactionPin.mockResolvedValue('654321');
    const onComplete = jest.fn();
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<PinPad onComplete={onComplete} />); });
    expect(onComplete).toHaveBeenCalledWith('654321', true);
    await act(async () => { tree.update(<PinPad onComplete={onComplete} busy />); });
    await act(async () => { tree.update(<PinPad onComplete={onComplete} busy={false} />); });
    // "Tap the icon to scan again" scans again.
    await act(async () => {
      tree.root.findAllByProps({ accessibilityLabel: 'Approve with fingerprint' })[0].props.onPress();
    });
    expect(onComplete).toHaveBeenCalledTimes(2);
    await act(async () => { tree.update(<PinPad onComplete={onComplete} busy />); });
    await act(async () => { tree.update(<PinPad onComplete={onComplete} busy={false} />); });
    // And "Use PIN instead" gives a keypad that takes a PIN.
    await act(async () => {
      tree.root.findAllByProps({ accessibilityLabel: 'Use PIN instead' })[0].props.onPress();
    });
    for (const digit of ['1', '2', '3', '4', '5', '6']) {
      await act(async () => { tree.root.findByProps({ accessibilityLabel: `Digit ${digit}` }).props.onPress(); });
    }
    act(() => { jest.advanceTimersByTime(150); });
    expect(onComplete).toHaveBeenCalledTimes(3);
    expect(onComplete).toHaveBeenLastCalledWith('123456', false);
    act(() => tree.unmount());
  });

  it('stays locked while a fingerprint submission is still in flight', async () => {
    const bio = require('@/lib/biometrics');
    const store = require('@/lib/secureStore');
    bio.isBiometricTxnEnabled.mockResolvedValue(true);
    bio.isBiometricAvailable.mockResolvedValue(true);
    bio.biometricLabel.mockResolvedValue('fingerprint');
    store.hasTransactionPin.mockResolvedValue(true);
    store.getTransactionPin.mockResolvedValue('654321');
    const onComplete = jest.fn();
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<PinPad onComplete={onComplete} />); });
    expect(onComplete).toHaveBeenCalledTimes(1);
    // The parent has not rendered busy yet: nothing more may be submitted.
    await act(async () => {
      tree.root.findAllByProps({ accessibilityLabel: 'Approve with fingerprint' })[0].props.onPress();
    });
    await act(async () => {
      tree.root.findAllByProps({ accessibilityLabel: 'Use PIN instead' })[0].props.onPress();
    });
    for (const digit of ['1', '2', '3', '4', '5', '6']) {
      await act(async () => { tree.root.findByProps({ accessibilityLabel: `Digit ${digit}` }).props.onPress(); });
    }
    act(() => { jest.advanceTimersByTime(150); });
    expect(onComplete).toHaveBeenCalledTimes(1);
    act(() => tree.unmount());
  });

  it('keeps the cached PIN when a typed PIN is refused', async () => {
    const store = require('@/lib/secureStore');
    const onComplete = jest.fn();
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<PinPad onComplete={onComplete} autoBiometric={false} />); });
    for (const digit of ['1', '2', '3', '4', '5', '6']) {
      await act(async () => { tree.root.findByProps({ accessibilityLabel: `Digit ${digit}` }).props.onPress(); });
    }
    act(() => { jest.advanceTimersByTime(150); });
    await act(async () => {
      tree.update(<PinPad onComplete={onComplete} autoBiometric={false} error="Incorrect transaction PIN" />);
    });
    expect(store.clearTransactionPin).not.toHaveBeenCalled();
    act(() => tree.unmount());
  });

  it('does not race biometric approval against a queued manual PIN', async () => {
    const bio = require('@/lib/biometrics');
    const store = require('@/lib/secureStore');
    bio.isBiometricTxnEnabled.mockResolvedValue(true);
    bio.isBiometricAvailable.mockResolvedValue(true);
    bio.biometricLabel.mockResolvedValue('fingerprint');
    store.hasTransactionPin.mockResolvedValue(true);
    store.getTransactionPin.mockResolvedValue('654321');
    const onComplete = jest.fn();
    let tree!: renderer.ReactTestRenderer;
    await act(async () => { tree = renderer.create(<PinPad onComplete={onComplete} autoBiometric={false} />); });
    for (const digit of ['1', '2', '3', '4', '5', '6']) {
      await act(async () => { tree.root.findByProps({ accessibilityLabel: `Digit ${digit}` }).props.onPress(); });
    }
    await act(async () => { tree.root.findByProps({ accessibilityLabel: 'Use biometric approval' }).props.onPress(); });
    act(() => { jest.advanceTimersByTime(150); });
    expect(store.getTransactionPin).not.toHaveBeenCalled();
    expect(onComplete).toHaveBeenCalledTimes(1);
    expect(onComplete).toHaveBeenCalledWith('123456', false);
    act(() => tree.unmount());
  });


  describe('fingerprint first (18 Nov 2026)', () => {
    const fingerprintOn = () => {
      const bio = require('@/lib/biometrics');
      const store = require('@/lib/secureStore');
      bio.isBiometricTxnEnabled.mockResolvedValue(true);
      bio.isBiometricAvailable.mockResolvedValue(true);
      bio.biometricLabel.mockResolvedValue('fingerprint');
      store.hasTransactionPin.mockResolvedValue(true);
      store.getTransactionPin.mockResolvedValue(null);
      return store;
    };
    beforeEach(() => require('@/lib/payApproval').__resetPayApproval());

    it('opens on the fingerprint when it is on for payments', async () => {
      const store = fingerprintOn();
      let tree!: renderer.ReactTestRenderer;
      await act(async () => { tree = renderer.create(<PinPad onComplete={jest.fn()} />); });
      expect(tree.root.findAllByProps({ accessibilityLabel: 'Approve with fingerprint' }).length).toBeGreaterThan(0);
      expect(store.getTransactionPin).toHaveBeenCalledTimes(1);
      act(() => tree.unmount());
    });

    it('opens on the keypad after Use Payment PIN, with the fingerprint still a key away', async () => {
      const store = fingerprintOn();
      require('@/lib/payApproval').preferKeypadOnce();
      let tree!: renderer.ReactTestRenderer;
      await act(async () => { tree = renderer.create(<PinPad onComplete={jest.fn()} />); });
      expect(tree.root.findAllByProps({ accessibilityLabel: 'Digit 1' }).length).toBeGreaterThan(0);
      expect(tree.root.findAllByProps({ accessibilityLabel: 'Use biometric approval' }).length).toBeGreaterThan(0);
      expect(store.getTransactionPin).not.toHaveBeenCalled();
      act(() => tree.unmount());
      // only that one pad: the next opens on the fingerprint again
      await act(async () => { tree = renderer.create(<PinPad onComplete={jest.fn()} />); });
      expect(store.getTransactionPin).toHaveBeenCalledTimes(1);
      act(() => tree.unmount());
    });

    it('records a typed PIN, so the receipt can offer the fingerprint', async () => {
      const approval = require('@/lib/payApproval');
      const spy = jest.spyOn(approval, 'noteApproval');
      const onComplete = jest.fn();
      let tree!: renderer.ReactTestRenderer;
      await act(async () => { tree = renderer.create(<PinPad onComplete={onComplete} autoBiometric={false} />); });
      for (const digit of ['1', '2', '3', '4', '5', '6']) {
        await act(async () => { tree.root.findByProps({ accessibilityLabel: `Digit ${digit}` }).props.onPress(); });
      }
      act(() => { jest.advanceTimersByTime(150); });
      expect(onComplete).toHaveBeenCalledWith('123456', false);
      expect(spy).toHaveBeenLastCalledWith('pin');
      spy.mockRestore();
      act(() => tree.unmount());
    });

    it('records a scan as a scan', async () => {
      const store = fingerprintOn();
      store.getTransactionPin.mockResolvedValue('654321');
      const approval = require('@/lib/payApproval');
      const spy = jest.spyOn(approval, 'noteApproval');
      const onComplete = jest.fn();
      let tree!: renderer.ReactTestRenderer;
      await act(async () => { tree = renderer.create(<PinPad onComplete={onComplete} />); });
      expect(onComplete).toHaveBeenCalledWith('654321', true);
      expect(spy).toHaveBeenLastCalledWith('biometric');
      spy.mockRestore();
      act(() => tree.unmount());
    });
  });
});
