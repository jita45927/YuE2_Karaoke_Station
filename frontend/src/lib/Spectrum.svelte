<script lang="ts">
  import { onMount } from 'svelte';
  import {
    readAudioFrequencyData,
    SPECTRUM_FREQUENCY_BIN_COUNT,
  } from './audioGraph.ts';
  import { createPlaybackAnimation } from './spectrumAnimation.ts';
  import type { PlaybackAnimation } from './spectrumAnimation.ts';
  import { computeBandLevels, drawSpectrum, SPECTRUM_BAR_COUNT } from './spectrumRenderer.ts';
  import { DEFAULT_SPECTRUM_STYLE } from './spectrumStyles.ts';
  import type { SpectrumStyleId } from './spectrumStyles.ts';

  export let playing = false;
  export let style: SpectrumStyleId = DEFAULT_SPECTRUM_STYLE;

  let canvas: HTMLCanvasElement;
  let animation: PlaybackAnimation | null = null;
  let redraw: (() => void) | null = null;

  $: animation?.setPlaying(playing);
  $: if (style && redraw) redraw();

  onMount(() => {
    const canvasContext = canvas.getContext('2d');
    if (!canvasContext) return;
    const context: CanvasRenderingContext2D = canvasContext;

    const frequencies = new Uint8Array(SPECTRUM_FREQUENCY_BIN_COUNT);
    const smoothed = new Array<number>(SPECTRUM_BAR_COUNT).fill(0);

    function draw(): void {
      const ratio = Math.min(window.devicePixelRatio || 1, 2);
      const width = Math.max(1, Math.round(canvas.clientWidth * ratio));
      const height = Math.max(1, Math.round(canvas.clientHeight * ratio));
      if (canvas.width !== width) canvas.width = width;
      if (canvas.height !== height) canvas.height = height;

      if (!readAudioFrequencyData(frequencies)) frequencies.fill(0);
      const levels = computeBandLevels(frequencies, SPECTRUM_BAR_COUNT);
      for (let index = 0; index < levels.length; index += 1) {
        const target = levels[index];
        const current = smoothed[index];
        // 快起慢落，让柱形/波形在鼓点后平滑回落
        smoothed[index] = current + (target - current) * (target > current ? 0.5 : 0.12);
      }

      const styles = getComputedStyle(canvas);
      drawSpectrum({
        context,
        width,
        height,
        ratio,
        levels: smoothed,
        palette: {
          accent: styles.getPropertyValue('--accent').trim() || '#dfff5c',
          soft: styles.getPropertyValue('--accent-soft').trim() || '#b8cf65',
          rgb: styles.getPropertyValue('--accent-rgb').trim() || '232, 255, 101',
        },
        style,
        time: performance.now(),
      });
    }

    const loop = createPlaybackAnimation(draw);
    const handleVisibility = () => loop.setHidden(document.hidden);
    const handleResize = () => {
      if (!document.hidden) draw();
    };
    document.addEventListener('visibilitychange', handleVisibility);
    window.addEventListener('resize', handleResize);
    animation = loop;
    redraw = () => {
      if (!document.hidden) draw();
    };
    loop.setHidden(document.hidden);
    loop.setPlaying(playing);
    draw();

    return () => {
      animation = null;
      redraw = null;
      loop.destroy();
      document.removeEventListener('visibilitychange', handleVisibility);
      window.removeEventListener('resize', handleResize);
    };
  });
</script>

<canvas bind:this={canvas} aria-label="实时音频频谱">实时音频频谱</canvas>

<style>
  canvas {
    display: block;
    width: 100%;
    height: 100%;
  }
</style>
