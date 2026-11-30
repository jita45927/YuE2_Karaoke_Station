/// <reference types="vite/client" />

import type { DesktopBridge, DesktopLyricsRendererBridge } from './lib/types';

declare global {
  interface Window {
    karaoke?: DesktopBridge;
    desktopLyrics?: DesktopLyricsRendererBridge;
  }
}

export {};
