import { mount } from 'svelte';
import App from './App.svelte';
import './app.css';
import { initAccentTheme } from './lib/accentTheme.ts';

initAccentTheme();

const app = mount(App, {
  target: document.getElementById('app')!,
});

export default app;
