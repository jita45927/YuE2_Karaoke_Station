import { mount } from 'svelte';
import DesktopLyricsApp from './lib/DesktopLyricsApp.svelte';
import { initAccentTheme, watchAccentThemeChanges } from './lib/accentTheme.ts';

initAccentTheme();
watchAccentThemeChanges();

const app = mount(DesktopLyricsApp, {
  target: document.getElementById('app')!,
});

export default app;
