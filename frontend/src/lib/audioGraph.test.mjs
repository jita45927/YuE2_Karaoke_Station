import test from 'node:test';
import assert from 'node:assert/strict';
import {
  PlayerAudioGraph,
  SPECTRUM_FFT_SIZE,
  SPECTRUM_FREQUENCY_BIN_COUNT,
} from './audioGraph.ts';
import { EQ_BAND_FREQUENCIES, EQ_PRESETS } from './eqPresets.ts';

class FakeAudioParam {
  constructor(value = 0) {
    this.value = value;
  }
}

class FakeAudioNode {
  constructor() {
    this.connections = [];
    this.disconnectCalls = 0;
  }

  connect(target) {
    this.connections.push(target);
    return target;
  }

  disconnect() {
    this.disconnectCalls += 1;
    this.connections = [];
  }
}

class FakeBiquadFilter extends FakeAudioNode {
  constructor() {
    super();
    this.type = 'lowpass';
    this.frequency = new FakeAudioParam();
    this.Q = new FakeAudioParam();
    this.gain = new FakeAudioParam();
  }
}

class FakeAnalyser extends FakeAudioNode {
  constructor() {
    super();
    this.fftSize = 2048;
    this.smoothingTimeConstant = 0;
  }

  get frequencyBinCount() {
    return this.fftSize / 2;
  }

  getByteFrequencyData(data) {
    data.fill(173);
  }
}

class FakeAudioContext {
  constructor() {
    this.state = 'suspended';
    this.destination = new FakeAudioNode();
    this.filters = [];
    this.analysers = [];
    this.sources = [];
    this.resumeCalls = 0;
    this.closeCalls = 0;
  }

  createBiquadFilter() {
    const filter = new FakeBiquadFilter();
    this.filters.push(filter);
    return filter;
  }

  createAnalyser() {
    const analyser = new FakeAnalyser();
    this.analysers.push(analyser);
    return analyser;
  }

  createMediaElementSource(element) {
    const source = new FakeAudioNode();
    source.element = element;
    this.sources.push(source);
    return source;
  }

  async resume() {
    this.resumeCalls += 1;
    this.state = 'running';
  }

  async close() {
    this.closeCalls += 1;
    this.state = 'closed';
  }
}

function createFakeGraph() {
  const contexts = [];
  const graph = new PlayerAudioGraph(() => {
    const context = new FakeAudioContext();
    contexts.push(context);
    return context;
  });
  return { graph, contexts };
}

test('音频图只创建一次，连接为 MediaElementSource→EQ 链→Analyser→destination', () => {
  const { graph, contexts } = createFakeGraph();
  const audio = { src: 'first.mp3' };
  graph.bind(audio);
  graph.bind(audio);
  audio.src = 'next.mp3';
  graph.bind(audio);

  assert.equal(contexts.length, 1);
  const context = contexts[0];
  assert.equal(context.sources.length, 1);
  assert.equal(context.filters.length, EQ_BAND_FREQUENCIES.length);
  assert.equal(context.analysers.length, 1);
  const source = context.sources[0];
  const analyser = context.analysers[0];
  assert.equal(source.element, audio);
  assert.equal(source.connections[0], context.filters[0]);
  for (let index = 0; index < context.filters.length - 1; index += 1) {
    assert.equal(context.filters[index].connections[0], context.filters[index + 1]);
  }
  assert.equal(context.filters.at(-1).connections[0], analyser);
  assert.equal(analyser.connections[0], context.destination);
  assert.equal(analyser.fftSize, SPECTRUM_FFT_SIZE);
  assert.equal(analyser.frequencyBinCount, SPECTRUM_FREQUENCY_BIN_COUNT);
  assert.deepEqual(context.filters.map((filter) => filter.frequency.value), [...EQ_BAND_FREQUENCIES]);
  graph.dispose();
});

test('预设即时更新全部 BiquadFilter 增益，Analyser 返回真实频率数据', () => {
  const { graph, contexts } = createFakeGraph();
  graph.bind({});
  const context = contexts[0];
  for (const preset of EQ_PRESETS) {
    graph.setPreset(preset.id);
    assert.deepEqual(context.filters.map((filter) => filter.gain.value), [...preset.gains]);
  }

  const frequencies = new Uint8Array(SPECTRUM_FREQUENCY_BIN_COUNT);
  assert.equal(graph.readFrequencyData(frequencies), true);
  assert.ok(frequencies.every((value) => value === 173));
  const tooSmall = new Uint8Array(4);
  assert.equal(graph.readFrequencyData(tooSmall), false);
  assert.ok(tooSmall.every((value) => value === 0));
  graph.dispose();
});

test('用户手势解锁恢复同一 AudioContext，卸载断节点并关闭一次', async () => {
  const { graph, contexts } = createFakeGraph();
  graph.bind({});
  const context = contexts[0];
  assert.equal(await graph.unlock(), true);
  assert.equal(await graph.unlock(), true);
  assert.equal(context.resumeCalls, 1);

  const nodes = [context.sources[0], ...context.filters, context.analysers[0]];
  graph.dispose();
  graph.dispose();
  assert.equal(context.closeCalls, 1);
  assert.ok(nodes.every((node) => node.disconnectCalls === 1));
  assert.equal(graph.readFrequencyData(new Uint8Array(SPECTRUM_FREQUENCY_BIN_COUNT)), false);
});

test('更换音频元素时释放旧图，任意时刻只保留一个上下文', () => {
  const { graph, contexts } = createFakeGraph();
  graph.bind({});
  const firstContext = contexts[0];
  graph.bind({});
  assert.equal(contexts.length, 2);
  assert.equal(firstContext.closeCalls, 1);
  assert.equal(firstContext.sources[0].disconnectCalls, 1);
  graph.dispose();
  assert.equal(contexts[1].closeCalls, 1);
});
