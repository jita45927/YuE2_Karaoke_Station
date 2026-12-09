<script lang="ts">
  import { onMount } from 'svelte';
  import { createPatchCoalescer } from './appearanceCoalesce.ts';
  import { getDesktopLyricsBridge } from './desktopLyrics.ts';
  import type {
    DesktopLyricsAppearancePatch,
    DesktopLyricsBridge,
    DesktopLyricsSnapshot,
  } from './types.ts';

  const alignmentOptions = [
    { value: 'left' as const, label: '左对齐' },
    { value: 'center' as const, label: '居中' },
    { value: 'right' as const, label: '右对齐' },
  ];

  let bridge: DesktopLyricsBridge | null = null;
  let snapshot: DesktopLyricsSnapshot | null = null;
  let busy = false;
  let error: string | null = null;

  // 外观补丁合并提交，避免滑块拖动时高频触发 IPC
  const appearanceQueue = createPatchCoalescer<DesktopLyricsAppearancePatch>(
    (patch) => bridge!.updateAppearance(patch),
    {
      onError: (reason) => {
        error = reason instanceof Error ? reason.message : '桌面歌词外观保存失败';
      },
    },
  );

  async function run(action: () => Promise<DesktopLyricsSnapshot>): Promise<void> {
    if (busy) return;
    busy = true;
    error = null;
    try {
      snapshot = await action();
    } catch (reason) {
      error = reason instanceof Error ? reason.message : '桌面歌词操作失败';
    } finally {
      busy = false;
    }
  }

  // 先本地乐观更新，再入队合并提交
  function applyAppearance(patch: DesktopLyricsAppearancePatch): void {
    if (!bridge) return;
    error = null;
    if (snapshot) {
      snapshot = { ...snapshot, appearance: { ...snapshot.appearance, ...patch } };
    }
    appearanceQueue.push(patch);
  }

  onMount(() => {
    bridge = getDesktopLyricsBridge();
    if (!bridge) {
      error = '当前环境不支持桌面歌词';
      return;
    }
    const currentBridge = bridge;
    const unsubscribe = currentBridge.onSettingsChanged((nextSnapshot) => {
      snapshot = nextSnapshot;
    });
    void currentBridge.getSnapshot()
      .then((initialSnapshot) => { snapshot = initialSnapshot; })
      .catch((reason: unknown) => {
        error = reason instanceof Error ? reason.message : '桌面歌词设置读取失败';
      });
    return () => {
      unsubscribe();
      appearanceQueue.dispose();
    };
  });
</script>

<section class="desktop-lyrics-controls" aria-label="桌面歌词设置">
  <div class="heading">
    <div>
      <strong>桌面歌词</strong>
      <span>{snapshot?.visible ? '已显示' : '已隐藏'}{snapshot?.locked ? ' · 已锁定' : ''}</span>
    </div>
    <button
      type="button"
      disabled={!bridge || busy}
      on:click={() => bridge && void run(() => snapshot?.visible ? bridge!.hide() : bridge!.show())}
    >{snapshot?.visible ? '隐藏歌词' : '显示歌词'}</button>
  </div>

  <div class="settings-grid">
    <label>
      <span>字号 <output>{snapshot?.appearance.fontSize ?? 42}px</output></span>
      <input
        aria-label="桌面歌词字号"
        type="range" min="18" max="45" step="1"
        value={snapshot?.appearance.fontSize ?? 42}
        disabled={!bridge}
        on:input={(event) => applyAppearance({ fontSize: Number(event.currentTarget.value) })}
        on:change={() => void appearanceQueue.flushNow()}
      />
    </label>
    <label>
      <span>歌词框宽度 <output>{snapshot?.appearance.windowWidth ?? 700}px</output></span>
      <input
        aria-label="桌面歌词窗口宽度"
        type="range" min="360" max="1600" step="10"
        value={snapshot?.appearance.windowWidth ?? 700}
        disabled={!bridge}
        on:input={(event) => {
          void bridge?.setBoundsGuide(true);
          applyAppearance({ windowWidth: Number(event.currentTarget.value) });
        }}
        on:change={() => {
          void bridge?.setBoundsGuide(false);
          void appearanceQueue.flushNow();
        }}
      />
    </label>
    <label>
      <span>透明度 <output>{Math.round((snapshot?.appearance.opacity ?? 0.92) * 100)}%</output></span>
      <input
        aria-label="桌面歌词透明度"
        type="range" min="0.15" max="1" step="0.01"
        value={snapshot?.appearance.opacity ?? 0.92}
        disabled={!bridge}
        on:input={(event) => applyAppearance({ opacity: Number(event.currentTarget.value) })}
        on:change={() => void appearanceQueue.flushNow()}
      />
    </label>
    <label>
      <span>描边 <output>{snapshot?.appearance.strokeWidth ?? 2}px</output></span>
      <input
        aria-label="桌面歌词描边宽度"
        type="range" min="0" max="8" step="0.5"
        value={snapshot?.appearance.strokeWidth ?? 2}
        disabled={!bridge}
        on:input={(event) => applyAppearance({ strokeWidth: Number(event.currentTarget.value) })}
        on:change={() => void appearanceQueue.flushNow()}
      />
    </label>
    <label>
      <span>阴影模糊 <output>{snapshot?.appearance.shadowBlur ?? 12}px</output></span>
      <input
        aria-label="桌面歌词阴影模糊"
        type="range" min="0" max="32" step="1"
        value={snapshot?.appearance.shadowBlur ?? 12}
        disabled={!bridge || !snapshot?.appearance.shadow}
        on:input={(event) => applyAppearance({ shadowBlur: Number(event.currentTarget.value) })}
        on:change={() => void appearanceQueue.flushNow()}
      />
    </label>
    <label class="color-setting">
      <span>文字颜色</span>
      <input
        aria-label="桌面歌词文字颜色"
        type="color"
        value={snapshot?.appearance.color ?? '#ffffff'}
        disabled={!bridge}
        on:input={(event) => applyAppearance({ color: event.currentTarget.value })}
        on:change={() => void appearanceQueue.flushNow()}
      />
    </label>
    <label class="color-setting">
      <span>描边颜色</span>
      <input
        aria-label="桌面歌词描边颜色"
        type="color"
        value={snapshot?.appearance.strokeColor ?? '#101014'}
        disabled={!bridge}
        on:input={(event) => applyAppearance({ strokeColor: event.currentTarget.value })}
        on:change={() => void appearanceQueue.flushNow()}
      />
    </label>
  </div>

  <div class="alignment-setting">
    <span>对齐方式</span>
    <div class="alignment-options" role="radiogroup" aria-label="桌面歌词对齐方式">
      {#each alignmentOptions as option}
        <button
          type="button"
          class:active={(snapshot?.appearance.alignment ?? 'center') === option.value}
          aria-pressed={(snapshot?.appearance.alignment ?? 'center') === option.value}
          disabled={!bridge}
          on:click={() => {
            applyAppearance({ alignment: option.value });
            void appearanceQueue.flushNow();
          }}
        >{option.label}</button>
      {/each}
    </div>
  </div>

  <div class="toggles">
    <label>
      <input
        type="checkbox"
        checked={snapshot?.appearance.shadow ?? true}
        disabled={!bridge}
        on:change={(event) => {
          applyAppearance({ shadow: event.currentTarget.checked });
          void appearanceQueue.flushNow();
        }}
      />
      文字阴影
    </label>
    <button
      type="button"
      class="unlock-button"
      disabled={!bridge || busy}
      on:click={() => bridge && void run(() => bridge!.setLocked(!(snapshot?.locked ?? false)))}
    >{snapshot?.locked ? '解锁桌面歌词' : '锁定并鼠标穿透'}</button>
  </div>

  {#if snapshot?.locked}<p class="hint">已启用鼠标穿透；拖动前请先从此处解锁。</p>{/if}
  {#if error}<p class="error" role="alert">{error}</p>{/if}
</section>

<style>
  .desktop-lyrics-controls { display: grid; gap: 14px; padding: 14px; border: 1px solid rgba(255,255,255,.08); border-radius: 10px; color: #b8b8c2; background: rgba(255,255,255,.025); font-size: 11px; }
  .heading, .heading > div, .toggles, label > span { display: flex; align-items: center; }
  .heading { justify-content: space-between; gap: 12px; }
  .heading > div { gap: 9px; }
  strong { color: #e3e3e9; font-size: 12px; }
  .heading span, .hint { color: #777781; font-size: 10px; }
  button { padding: 7px 11px; border: 1px solid rgba(var(--accent-rgb, 232, 255, 101), .22); border-radius: 6px; color: var(--accent-soft, #dff59a); background: rgba(var(--accent-rgb, 232, 255, 101), .06); cursor: pointer; }
  button:disabled, input:disabled { opacity: .45; cursor: default; }
  .settings-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px 18px; }
  .settings-grid label { display: grid; gap: 6px; min-width: 0; }
  label > span { justify-content: space-between; }
  output { color: #777781; font-variant-numeric: tabular-nums; }
  input[type="range"] { width: 100%; accent-color: var(--accent, #b8cf65); }
  .settings-grid .color-setting { display: flex; align-items: center; justify-content: space-between; }
  input[type="color"] { width: 40px; height: 25px; padding: 2px; border: 1px solid #3a3a43; border-radius: 5px; background: transparent; }
  .alignment-setting { display: grid; gap: 8px; }
  .alignment-setting > span { color: #b8b8c2; }
  .alignment-options { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px; }
  .alignment-options button { padding: 6px 8px; font-size: 11px; }
  .alignment-options button.active { border-color: rgba(var(--accent-rgb, 232, 255, 101), .6); color: var(--accent, #dff59a); background: rgba(var(--accent-rgb, 232, 255, 101), .16); }
  .toggles { justify-content: space-between; gap: 12px; }
  .toggles label { display: flex; align-items: center; gap: 7px; }
  input[type="checkbox"] { accent-color: var(--accent, #b8cf65); }
  .unlock-button { border-color: rgba(255,255,255,.13); color: #c5c5ce; background: rgba(255,255,255,.04); }
  .hint, .error { margin: 0; line-height: 1.5; }
  .error { color: #d99595; }
  @media (max-width: 620px) { .settings-grid { grid-template-columns: 1fr; } }
</style>
