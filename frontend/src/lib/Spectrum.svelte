<script lang="ts">
  import { onMount } from 'svelte';
  import {
    readAudioFrequencyData,
    SPECTRUM_FREQUENCY_BIN_COUNT,
  } from './audioGraph.ts';
  import { createPlaybackAnimation } from './spectrumAnimation.ts';
  import type { PlaybackAnimation } from './spectrumAnimation.ts';

  export let playing = false;

  let canvas: HTMLCanvasElement;
  let animation: PlaybackAnimation | null = null;

  $: animation?.setPlaying(playing);

  onMount(() => {
    const canvasContext = canvas.getContext('2d');
    if (!canvasContext) return;
    const context: CanvasRenderingContext2D = canvasContext;

    const frequencies = new Uint8Array(SPECTRUM_FREQUENCY_BIN_COUNT);
    const barCount = 24;

    function draw(): void {
      const ratio = Math.min(window.devicePixelRatio || 1, 2);
      const width = Math.max(1, Math.round(canvas.clientWidth * ratio));
      const height = Math.max(1, Math.round(canvas.clientHeight * ratio));
      if (canvas.width !== width) canvas.width = width;
      if (canvas.height !== height) canvas.height = height;

      if (!readAudioFrequencyData(frequencies)) frequencies.fill(0);
      context.clearRect(0, 0, width, height);
      context.fillStyle =
        getComputedStyle(canvas).getPropertyValue('--accent').trim() || '#dfff5c';
      const slotWidth = width / barCount;
      const barWidth = Math.max(1, slotWidth * 0.55);
      for (let index = 0; index < barCount; index += 1) {
        const start = Math.floor(Math.pow(index / barCount, 1.6) * frequencies.length);
        const end = Math.min(
          frequencies.length,
          Math.max(start + 1, Math.floor(Math.pow((index + 1) / barCount, 1.6) * frequencies.length)),
        );
        let sum = 0;
        for (let bin = start; bin < end; bin += 1) sum += frequencies[bin];
        const level = sum / Math.max(end - start, 1) / 255;
        const barHeight = Math.max(ratio, level * (height - 2 * ratio));
        context.fillRect(index * slotWidth + (slotWidth - barWidth) / 2, height - barHeight, barWidth, barHeight);
      }
    }

    const loop = createPlaybackAnimation(draw);
    const handleVisibility = () => loop.setHidden(document.hidden);
    const handleResize = () => {
      if (!document.hidden) draw();
    };
    document.addEventListener('visibilitychange', handleVisibility);
    window.addEventListener('resize', handleResize);
    animation = loop;
    loop.setHidden(document.hidden);
    loop.setPlaying(playing);
    draw();

    return () => {
      animation = null;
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
