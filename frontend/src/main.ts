import { mount } from 'svelte';
import App from './App.svelte';
import './app.css';
import { initAccentTheme } from './lib/accentTheme.ts';
import { installApiTokenFetch } from './lib/apiToken.ts';

installApiTokenFetch();
initAccentTheme();

const app = mount(App, {
  target: document.getElementById('app')!,
});

export default app;
