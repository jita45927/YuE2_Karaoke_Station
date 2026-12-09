<script lang="ts">
  import { createEventDispatcher, onMount } from 'svelte';

  const dispatch = createEventDispatcher<{ close: void }>();
  let dialogElement: HTMLDivElement;

  onMount(() => {
    dialogElement?.focus();
  });

  function handleKeydown(event: KeyboardEvent): void {
    if (event.key === 'Escape') {
      event.preventDefault();
      dispatch('close');
    }
  }
</script>

<svelte:window on:keydown={handleKeydown} />

<div class="help-backdrop">
  <div
    class="help-dialog"
    role="dialog"
    aria-modal="true"
    aria-labelledby="help-title"
    tabindex="-1"
    bind:this={dialogElement}
  >
    <header class="help-heading">
      <div>
        <span class="eyebrow">QUICK START</span>
        <h2 id="help-title">使用说明</h2>
        <p>第一次使用？花一分钟看完下面几步就能开始创作。</p>
      </div>
      <button type="button" class="close-button" aria-label="关闭使用说明" on:click={() => dispatch('close')}>×</button>
    </header>

    <div class="help-scroll">
      <section>
        <h3><span>1</span>先配置 API（首次必做）</h3>
        <ul>
          <li>点击顶栏齿轮按钮打开「应用设置」，在「OpenAI 兼容大模型」中填写 Base URL、模型名和 API Key；不配置就无法与助手对话。</li>
          <li>例如 RunningHub：Base URL 填 <code>https://llm.runninghub.cn/v1</code>，模型填 <code>deepseek/deepseek-v4.1-flash</code>；也可使用 DeepSeek 官方：<code>https://api.deepseek.com/v1</code> 和 <code>deepseek-flash</code>。</li>
          <li>若要云端生成歌曲，还需在同一页填写 RunningHub 的 API Key（Workflow ID 已内置，无需修改）；只用本地生成则不用填云端 Key，但需先下载本地引擎模型。</li>
        </ul>
      </section>

      <section>
        <h3><span>2</span>三步开始创作</h3>
        <ol>
          <li>在左侧对话框直接说出需求：主题、风格、语言、男女声、情绪，例如「写一首思念主题的中文女声流行歌，歌词押韵」。</li>
          <li>助手会先给出歌词和方案；确认没问题后点击「开始生成」，才会真正提交任务。</li>
          <li>生成完成后歌曲自动出现在右侧「我的音乐」，点击歌名即可播放。</li>
        </ol>
      </section>

      <section>
        <h3><span>3</span>和助手对话</h3>
        <ul>
          <li>写歌词、改歌词、改风格、查进度都可以直接说，例如「把这首改慢一点」「生成好了吗」。</li>
          <li>不确定怎么操作时直接问助手，例如「怎么调整歌词时间」「怎么导出歌曲」。</li>
          <li>生成完成后，任务提示会显示本次云端调用消耗的 RH 币或金额。</li>
        </ul>
      </section>

      <section>
        <h3><span>4</span>曲库、播放与歌词</h3>
        <ul>
          <li>右侧列表单击歌名播放；播放器支持音量、单曲/顺序/随机播放和均衡器；列表上方「导出」可导出歌曲与歌词。</li>
          <li>右键歌曲可选择：引用到对话、重新生成（换种子）、重新计算歌词、删除。</li>
          <li>歌词自动对齐并跟随播放；悬停某行用 ‹ › 微调开始时间（0.1 秒/次，按住 Shift 为 1 秒）。</li>
          <li>桌面歌词在「应用设置 → 桌面歌词」开启；默认鼠标穿透，按住上边框正中小圆点拖动，单击圆点播放/暂停，圆点颜色跟随主题色，锁定后不可拖动。</li>
        </ul>
      </section>

      <section>
        <h3><span>5</span>小提示</h3>
        <ul>
          <li>顶栏配色按钮可切换主题强调色；云端生成效果稳定但会产生费用，本地生成免费、速度取决于电脑性能。</li>
          <li>提示「本机服务未连接」时稍等会自动重连，仍不行就重启应用。</li>
        </ul>
      </section>
    </div>

    <footer class="help-footer">
      <span>随时可以点击左上角「使用说明」重新查看</span>
      <button type="button" class="primary-button" on:click={() => dispatch('close')}>开始使用</button>
    </footer>
  </div>
</div>

<style>
  .help-backdrop {
    position: fixed;
    inset: 0;
    z-index: 120;
    display: grid;
    place-items: center;
    padding: 28px;
    background: rgba(5, 5, 8, 0.76);
    backdrop-filter: blur(8px);
  }

  .help-dialog {
    width: min(680px, 100%);
    max-height: calc(100vh - 56px);
    display: flex;
    flex-direction: column;
    overflow: hidden;
    border: 1px solid #32323b;
    border-radius: 16px;
    background: #15151b;
    box-shadow: 0 28px 90px rgba(0, 0, 0, 0.5);
  }

  .help-dialog:focus {
    outline: none;
  }

  .help-heading {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 20px;
    padding: 24px 26px 19px;
    border-bottom: 1px solid var(--line);
  }

  .eyebrow {
    color: var(--accent);
    font-size: 9px;
    font-weight: 650;
    letter-spacing: 1.8px;
  }

  .help-heading h2 {
    margin: 6px 0 0;
    font-size: 22px;
  }

  .help-heading p {
    margin: 8px 0 0;
    color: #777781;
    font-size: 10px;
    line-height: 1.6;
  }

  .close-button {
    width: 30px;
    height: 30px;
    flex: 0 0 auto;
    padding: 0;
    border: 1px solid var(--line);
    border-radius: 7px;
    color: #9999a3;
    background: transparent;
    font-size: 22px;
    line-height: 1;
    cursor: pointer;
  }

  .help-scroll {
    min-height: 0;
    display: grid;
    gap: 16px;
    overflow-y: auto;
    padding: 20px 26px;
    scrollbar-width: thin;
    scrollbar-color: #383842 transparent;
  }

  section {
    padding: 15px 16px;
    border: 1px solid rgba(255, 255, 255, 0.075);
    border-radius: 10px;
  }

  h3 {
    display: flex;
    align-items: center;
    gap: 9px;
    margin: 0 0 9px;
    color: #dedde4;
    font-size: 13px;
  }

  h3 span {
    width: 20px;
    height: 20px;
    display: grid;
    place-items: center;
    border-radius: 50%;
    color: var(--accent-contrast);
    background: var(--accent);
    font-size: 10px;
    font-weight: 700;
  }

  ol,
  ul {
    display: grid;
    gap: 7px;
    margin: 0;
    padding-left: 18px;
    color: #a9a9b3;
    font-size: 11px;
    line-height: 1.7;
  }

  li::marker {
    color: var(--accent-soft);
  }

  code {
    padding: 1px 4px;
    border-radius: 4px;
    color: var(--accent-soft);
    background: rgba(var(--accent-rgb), 0.07);
    font-size: 10px;
  }

  .help-footer {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    padding: 16px 26px 20px;
    border-top: 1px solid var(--line);
  }

  .help-footer span {
    color: #666670;
    font-size: 9px;
    line-height: 1.6;
  }

  .primary-button {
    flex: 0 0 auto;
    padding: 9px 16px;
    border: 0;
    border-radius: 7px;
    color: var(--accent-contrast);
    background: var(--accent);
    font-size: 10px;
    font-weight: 600;
    cursor: pointer;
  }

  button:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }

  @media (max-width: 620px) {
    .help-heading,
    .help-scroll,
    .help-footer {
      padding-left: 18px;
      padding-right: 18px;
    }

    .help-footer {
      flex-direction: column;
      align-items: stretch;
    }

    .primary-button {
      width: 100%;
    }
  }
</style>
