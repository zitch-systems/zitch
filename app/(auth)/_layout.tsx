import React from 'react';
import { Stack } from 'expo-router';
import { useTheme } from '@/lib/theme';
import { useStackMotion } from '@/lib/pageMotion';

const AuthLayout = () => {
  const { c } = useTheme();
  const motion = useStackMotion();
  return (
    <Stack screenOptions={{ headerShown: false, contentStyle: { backgroundColor: c.bg }, ...motion }}>
      <Stack.Screen name="signin" />
      <Stack.Screen name="newdevice" />
      <Stack.Screen name="forgotpassword" />
      <Stack.Screen name="resetpassword" />
      <Stack.Screen name="resetpin" />
      <Stack.Screen name="register" />
      <Stack.Screen name="otp" />
      <Stack.Screen name="setpassword" />
      <Stack.Screen name="setpin" />
      <Stack.Screen name="setup" />
      <Stack.Screen name="setthumbprint" />
      <Stack.Screen name="completed" />
      <Stack.Screen name="securitysetup" />
      <Stack.Screen name="accountdetails" />
      <Stack.Screen name="kyc" />
      <Stack.Screen name="tier2" />
      <Stack.Screen name="tier3" />
      <Stack.Screen name="waapprove" />
    </Stack>
  );
};

export default AuthLayout;
