import { readonly, writable } from 'svelte/store';
import {
  DEFAULT_EQ_PRESET,
  EQ_BAND_FREQUENCIES,
  getEqPreset,
  isEqPresetId,
  readEqPreset,
  writeEqPreset,
} from './eqPresets.ts';
import type { EqPresetId } from './eqPresets.ts';

export const EQ_PREFERENCES_STORAGE_KEY = 'yue2.player.eq-preset.v1';
export const SPECTRUM_FFT_SIZE = 256;
export const SPECTRUM_FREQUENCY_BIN_COUNT = SPECTRUM_FFT_SIZE / 2;

type AudioContextFactory = () => AudioContext;

function createBrowserAudioContext(): AudioContext {
  if (typeof window === 'undefined') throw new Error('Web Audio is unavailable');
  const audioWindow = window as typeof window & { webkitAudioContext?: typeof AudioContext };
  const Context = window.AudioContext ?? audioWindow.webkitAudioContext;
  if (!Context) throw new Error('Web Audio is unavailable');
  return new Context();
}

function closeContext(context: AudioContext): void {
  if (context.state === 'closed') return;
  try {
    void context.close().catch(() => undefined);
  } catch {
    // Closing an already interrupted context must not interrupt player teardown.
  }
}

export class PlayerAudioGraph {
  private element: HTMLAudioElement | null = null;
  private context: AudioContext | null = null;
  private source: MediaElementAudioSourceNode | null = null;
  private filters: BiquadFilterNode[] = [];
  private analyser: AnalyserNode | null = null;
  private preset: EqPresetId = DEFAULT_EQ_PRESET;
  private readonly contextFactory: AudioContextFactory;

  constructor(contextFactory: AudioContextFactory = createBrowserAudioContext) {
    this.contextFactory = contextFactory;
  }

  bind(element: HTMLAudioElement): void {
    if (this.element === element && this.context) return;
    this.dispose();

    let context: AudioContext | null = null;
    let source: MediaElementAudioSourceNode | null = null;
    let analyser: AnalyserNode | null = null;
    const filters: BiquadFilterNode[] = [];
    try {
      context = this.contextFactory();
      for (const [index, frequency] of EQ_BAND_FREQUENCIES.entries()) {
        const filter = context.createBiquadFilter();
        filter.type = 'peaking';
        filter.frequency.value = frequency;
        filter.Q.value = 1.1;
        filter.gain.value = getEqPreset(this.preset).gains[index];
        filters.push(filter);
      }
      analyser = context.createAnalyser();
      analyser.fftSize = SPECTRUM_FFT_SIZE;
      analyser.smoothingTimeConstant = 0.8;
      source = context.createMediaElementSource(element);

      const chain: AudioNode[] = [source, ...filters, analyser, context.destination];
      for (let index = 0; index < chain.length - 1; index += 1) {
        chain[index].connect(chain[index + 1]);
      }
      this.element = element;
      this.context = context;
      this.source = source;
      this.filters = filters;
      this.analyser = analyser;
    } catch {
      source?.disconnect();
      for (const filter of filters) filter.disconnect();
      analyser?.disconnect();
      if (context) closeContext(context);
    }
  }

  async unlock(): Promise<boolean> {
    const context = this.context;
    if (!context || context.state === 'closed') return false;
    try {
      if (context.state !== 'running') await context.resume();
      return context.state === 'running';
    } catch {
      return false;
    }
  }

  setPreset(preset: EqPresetId): void {
    this.preset = preset;
    const gains = getEqPreset(preset).gains;
    for (const [index, filter] of this.filters.entries()) {
      filter.gain.value = gains[index];
    }
  }

  readFrequencyData(data: Uint8Array<ArrayBuffer>): boolean {
    if (!this.analyser || data.length < this.analyser.frequencyBinCount) return false;
    this.analyser.getByteFrequencyData(data);
    return true;
  }

  dispose(): void {
    const context = this.context;
    const source = this.source;
    const filters = this.filters;
    const analyser = this.analyser;
    this.element = null;
    this.context = null;
    this.source = null;
    this.filters = [];
    this.analyser = null;

    source?.disconnect();
    for (const filter of filters) filter.disconnect();
    analyser?.disconnect();
    if (context) closeContext(context);
  }
}

function preferenceStorage(): Storage | null {
  if (typeof window === 'undefined') return null;
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

const storage = preferenceStorage();
let initialPreset = DEFAULT_EQ_PRESET;
try {
  initialPreset = readEqPreset(storage?.getItem(EQ_PREFERENCES_STORAGE_KEY) ?? null);
} catch {
  // The neutral preset remains active when storage is unavailable.
}

const presetStore = writable<EqPresetId>(initialPreset);
const audioGraph = new PlayerAudioGraph();
audioGraph.setPreset(initialPreset);

export const equalizerPreset = readonly(presetStore);

export function bindAudioGraph(element: HTMLAudioElement): void {
  audioGraph.bind(element);
}

export function unlockAudioGraph(): Promise<boolean> {
  return audioGraph.unlock();
}

export function setEqualizerPreset(preset: EqPresetId): void {
  if (!isEqPresetId(preset)) return;
  presetStore.set(preset);
  audioGraph.setPreset(preset);
  try {
    storage?.setItem(EQ_PREFERENCES_STORAGE_KEY, writeEqPreset(preset));
  } catch {
    // EQ changes remain audible when persistence is blocked.
  }
}

export function readAudioFrequencyData(data: Uint8Array<ArrayBuffer>): boolean {
  return audioGraph.readFrequencyData(data);
}

export function releaseAudioGraph(): void {
  audioGraph.dispose();
}
