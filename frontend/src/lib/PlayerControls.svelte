<script lang="ts">
  import { onMount } from 'svelte';
  import { equalizerPreset, setEqualizerPreset } from './audioGraph.ts';
  import { EQ_PRESETS, isEqPresetId } from './eqPresets.ts';
  import { formatPlaybackTime } from './playbackModes.ts';
  import Spectrum from './Spectrum.svelte';
  import {
    SPECTRUM_STYLES,
    isSpectrumStyleId,
    persistSpectrumStyle,
    readStoredSpectrumStyle,
  } from './spectrumStyles.ts';
  import type { SpectrumStyleId } from './spectrumStyles.ts';
  import {
    bindAudio,
    currentSong,
    cycleMode,
    hasPlayableSongs,
    next,
    pause,
    playback,
    playerError,
    previous,
    seek,
    setVolume,
    toggleMute,
    togglePlayback,
  } from './playerStore.ts';
  import type { PlaybackMode } from './types.ts';

  let audioElement: HTMLAudioElement;
  let spectrumStyle: SpectrumStyleId = readStoredSpectrumStyle();

  const modeLabels: Record<PlaybackMode, string> = {
    sequential: '顺序播放',
    'repeat-one': '单曲循环',
    shuffle: '随机播放',
  };

  onMount(() => bindAudio(audioElement));

  function handleEqChange(event: Event): void {
    const preset = (event.currentTarget as HTMLSelectElement).value;
    if (isEqPresetId(preset)) setEqualizerPreset(preset);
  }

  function handleSpectrumStyleChange(event: Event): void {
    const value = (event.currentTarget as HTMLSelectElement).value;
    if (!isSpectrumStyleId(value)) return;
    spectrumStyle = value;
    persistSpectrumStyle(value);
  }

  function handleKeyboard(event: KeyboardEvent): void {
    if (event.ctrlKey || event.metaKey || event.altKey || event.repeat) return;
    // 有模式对话框打开时，阻止全局快捷键穿透到播放器
    if (document.querySelector('[aria-modal="true"]')) return;
    const target = event.target as HTMLElement | null;
    if (target?.closest('input, textarea, select, button, [contenteditable="true"]')) return;

    if (event.code === 'Space') {
      event.preventDefault();
      void togglePlayback();
    } else if (event.code === 'ArrowRight') {
      event.preventDefault();
      seek($playback.position_seconds + 5);
    } else if (event.code === 'ArrowLeft') {
      event.preventDefault();
      seek($playback.position_seconds - 5);
    } else if (event.code === 'ArrowUp') {
      event.preventDefault();
      setVolume($playback.volume + 0.05);
    } else if (event.code === 'ArrowDown') {
      event.preventDefault();
      setVolume($playback.volume - 0.05);
    } else if (event.code === 'KeyM') {
      event.preventDefault();
      toggleMute();
    }
  }
</script>

<svelte:window on:keydown={handleKeyboard} />

<audio bind:this={audioElement} preload="metadata" crossorigin="anonymous" aria-hidden="true"></audio>

<section class="player-block" aria-label="播放器">
  <div class="player-spectrum-wrap" class:playing={$playback.playing && !!$currentSong}>
    <Spectrum playing={$playback.playing} style={spectrumStyle} />
  </div>

  <div class="player-info">
    <div class="info-main">
      <strong>{$currentSong?.title || '尚未选择歌曲'}</strong>
      <span class="info-sub" class:playback-error={$playerError}>
        {$playerError
          ? $playerError
          : $currentSong
            ? ($playback.playing ? '正在播放' : '已暂停')
            : '享受你的音乐时刻'}
      </span>
    </div>

    <div class="player-buttons">
      <button
        type="button"
        class="mode-button"
        class:active={$playback.mode !== 'sequential'}
        aria-label={`播放模式：${modeLabels[$playback.mode]}，点击切换`}
        title={modeLabels[$playback.mode]}
        on:click={cycleMode}
      >
        {#if $playback.mode === 'shuffle'}
          <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M16 3h5v5M4 20 21 3M21 16v5h-5M15 15l6 6M4 4l5 5" /></svg>
        {:else}
          <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="m17 2 4 4-4 4M3 11V9a3 3 0 0 1 3-3h15M7 22l-4-4 4-4M21 13v2a3 3 0 0 1-3 3H3" /></svg>
          {#if $playback.mode === 'repeat-one'}<span class="repeat-one-label">1</span>{/if}
        {/if}
      </button>
      <button type="button" disabled={!$hasPlayableSongs} aria-label="上一首" on:click={() => void previous()}>
        <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M6 5v14M19 6l-9 6 9 6V6Z" /></svg>
      </button>
      <button
        type="button"
        class="play-button"
        disabled={!$hasPlayableSongs && !$currentSong}
        aria-label={$playback.playing ? '暂停' : '播放'}
        on:click={() => ($playback.playing ? pause() : void togglePlayback())}
      >
        {#if $playback.playing}
          <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M7 5h4v14H7zM14 5h4v14h-4z" /></svg>
        {:else}
          <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="m9 6 9 6-9 6V6Z" /></svg>
        {/if}
      </button>
      <button type="button" disabled={!$hasPlayableSongs} aria-label="下一首" on:click={() => void next()}>
        <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M18 5v14M5 6l9 6-9 6V6Z" /></svg>
      </button>
    </div>
  </div>

  <div class="player-footer">
    <div class="output-controls">
      <label class="eq-control">
        <span>频谱</span>
        <select aria-label="频谱风格" value={spectrumStyle} on:change={handleSpectrumStyleChange}>
          {#each SPECTRUM_STYLES as style}
            <option value={style.id}>{style.label}</option>
          {/each}
        </select>
      </label>
      <label class="eq-control">
        <span>EQ</span>
        <select aria-label="均衡器预设" value={$equalizerPreset} on:change={handleEqChange}>
          {#each EQ_PRESETS as preset}
            <option value={preset.id}>{preset.label}</option>
          {/each}
        </select>
      </label>
      <div class="volume">
        <button type="button" aria-label={$playback.muted ? '取消静音' : '静音'} on:click={toggleMute}>
          {#if $playback.muted || $playback.volume === 0}
            <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M11 5 6 9H3v6h3l5 4V5ZM16 9l5 6M21 9l-5 6" /></svg>
          {:else}
            <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M11 5 6 9H3v6h3l5 4V5ZM15 9a4 4 0 0 1 0 6M18 6a8 8 0 0 1 0 12" /></svg>
          {/if}
        </button>
        <input
          aria-label="音量大小"
          type="range"
          min="0"
          max="1"
          step="0.01"
          value={$playback.volume}
          on:input={(event) => setVolume(Number(event.currentTarget.value))}
        />
      </div>
    </div>

    <div class="timeline">
      <span>{formatPlaybackTime($playback.position_seconds)}</span>
      <input
        aria-label="播放进度"
        type="range"
        min="0"
        max={$playback.duration_seconds || 0}
        step="0.01"
        value={$playback.position_seconds}
        disabled={!$currentSong || !$playback.duration_seconds}
        on:input={(event) => seek(Number(event.currentTarget.value))}
      />
      <span>{formatPlaybackTime($playback.duration_seconds)}</span>
    </div>
  </div>
</section>

<style>
  audio { display: none; }

  .player-block {
    display: flex;
    flex-direction: column;
    gap: 14px;
    padding: 18px 20px 14px;
    border: 1px solid rgba(255, 255, 255, 0.06);
    border-radius: 16px;
    background: linear-gradient(155deg, rgba(30, 30, 38, 0.92), rgba(20, 20, 26, 0.88));
    box-shadow: 0 8px 32px rgba(0, 0, 0, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.03);
  }

  .player-spectrum-wrap {
    position: relative;
    height: 110px;
    overflow: hidden;
    border-radius: 10px;
    background: rgba(10, 10, 14, 0.6);
    border: 1px solid rgba(255, 255, 255, 0.04);
  }

  .player-spectrum-wrap.playing {
    background:
      linear-gradient(rgba(var(--accent-rgb), 0.045), rgba(var(--accent-rgb), 0.045)),
      rgba(10, 10, 14, 0.6);
    border-color: rgba(var(--accent-rgb), 0.12);
  }

  .player-info {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
  }

  .info-main {
    min-width: 0;
    display: flex;
    flex-direction: column;
    gap: 2px;
  }

  .info-main strong {
    max-width: 280px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    color: #ececf1;
    font-size: 13px;
    font-weight: 600;
    letter-spacing: -0.2px;
  }

  .info-sub {
    color: #686872;
    font-size: 10px;
  }

  .info-sub.playback-error {
    color: #d28a8f;
  }

  .player-buttons {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .player-buttons button,
  .volume button {
    display: grid;
    place-items: center;
    padding: 0;
    border: 0;
    border-radius: 8px;
    color: #7a7a84;
    background: transparent;
    cursor: pointer;
    transition: color 140ms ease, background 140ms ease, transform 140ms ease;
  }

  .player-buttons button:hover:not(:disabled),
  .volume button:hover:not(:disabled) {
    color: #e6e6eb;
    background: rgba(255, 255, 255, 0.05);
  }

  .player-buttons button:disabled {
    opacity: 0.32;
    cursor: default;
  }

  .player-buttons button:not(.play-button) {
    width: 30px;
    height: 30px;
  }

  .player-buttons .play-button {
    width: 40px;
    height: 40px;
    border-radius: 50%;
    color: #17171b;
    background: var(--accent);
    box-shadow: 0 2px 12px rgba(var(--accent-rgb), 0.28);
  }

  .player-buttons .play-button:hover:not(:disabled) {
    box-shadow: 0 0 0 4px rgba(var(--accent-rgb), 0.18);
    transform: scale(1.04);
  }

  .player-buttons svg {
    width: 16px;
    height: 16px;
  }

  .player-buttons .play-button svg {
    width: 18px;
    height: 18px;
    stroke: none;
  }

  .mode-button { position: relative; }
  .mode-button.active { color: var(--accent); }

  .repeat-one-label {
    position: absolute;
    top: 1px;
    right: -3px;
    font-size: 7px;
    font-weight: 700;
  }

  .player-footer {
    display: flex;
    flex-direction: column;
    gap: 10px;
  }

  .timeline {
    width: 100%;
    display: grid;
    grid-template-columns: 34px 1fr 34px;
    align-items: center;
    gap: 10px;
    color: #55555e;
    font-size: 10px;
    font-variant-numeric: tabular-nums;
  }

  .timeline input[type='range'] {
    width: 100%;
    height: 6px;
    padding: 4px 0;
    accent-color: var(--accent);
    cursor: pointer;
  }

  .output-controls {
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 14px;
    flex-shrink: 0;
  }

  .eq-control {
    display: flex;
    align-items: center;
    gap: 6px;
    color: #62626c;
    font-size: 9px;
    letter-spacing: 1px;
  }

  .eq-control select {
    width: 90px;
    height: 24px;
    padding: 0 6px;
    border: 1px solid #2d2d34;
    border-radius: 6px;
    color: #aaaab3;
    background: #1b1b21;
    font: inherit;
    font-size: 10px;
    letter-spacing: 0;
    cursor: pointer;
  }

  .eq-control select:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }

  .eq-control option {
    color: #dddde3;
    background: #1b1b21;
  }

  .volume {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .volume button {
    width: 28px;
    height: 28px;
    border-radius: 6px;
  }

  .volume button:disabled { opacity: 0.72; }

  .volume svg { width: 16px; height: 16px; }

  .volume input {
    width: 60px;
    height: 3px;
    accent-color: var(--accent);
  }

  input[type='range']:not(:disabled) { cursor: pointer; }
  input[type='range']:focus-visible { outline: 2px solid var(--accent); outline-offset: 5px; }
</style>
