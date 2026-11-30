import { mount } from 'svelte';
import DesktopLyricsApp from './lib/DesktopLyricsApp.svelte';

const app = mount(DesktopLyricsApp, {
  target: document.getElementById('app')!,
});

export default app;
