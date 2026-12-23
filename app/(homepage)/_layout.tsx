import React from 'react';
import { Tabs } from 'expo-router';
import AuthGuard from '@/components/AuthGuard';
import BottomNav from '@/components/design/BottomNav';
import Sidebar from '@/components/design/Sidebar';
import { useIsWide, useRailWidth } from '@/lib/device';
import { TAB_PAGES, useTabMotion } from '@/lib/pageMotion';

const HomeLayout = () => {
  const wide = useIsWide();
  const railW = useRailWidth();
  const motion = useTabMotion();
  return (
    <AuthGuard>
      <Tabs
        // Phone: bottom nav. Fold/tablet: left sidebar RAIL beside the scene.
        // bottom-tabs renders the custom tabBar at the bottom, so the
        // Sidebar positions itself absolutely on the left and we pad the scene by
        // the rail width here so content sits beside — not under — the rail.
        tabBar={(props) => (wide ? <Sidebar {...props} width={railW} /> : <BottomNav {...props} />)}
        screenOptions={{
          headerShown: false,
          ...motion.tab,
          sceneStyle: wide ? { paddingLeft: railW } : undefined,
        }}
      >
        <Tabs.Screen name="home" />
        <Tabs.Screen name="wallet" />
        <Tabs.Screen name="cards" />
        <Tabs.Screen name="me" />
        {/* Opened like pages, not tabs: they slide, and come after the tabs. */}
        {TAB_PAGES.map((name) => (
          <Tabs.Screen key={name} name={name} options={{ href: null, ...motion.page }} />
        ))}
      </Tabs>
    </AuthGuard>
  );
};

export default HomeLayout;
