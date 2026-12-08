const test = require('node:test');
const assert = require('node:assert/strict');

const {
  applyPermissionPolicy,
  createPermissionHandler,
  isAllowedExternalUrl,
} = require('../desktopLyrics.cjs');

function collectDecisions(handler, permissions) {
  const decisions = new Map();
  const warn = console.warn;
  console.warn = () => {};
  try {
    for (const permission of permissions) {
      let decision = null;
      handler({}, permission, (allowed) => { decision = allowed; });
      decisions.set(permission, decision);
    }
  } finally {
    console.warn = warn;
  }
  return decisions;
}

test('默认权限处理器拒绝所有未知权限', () => {
  const decisions = collectDecisions(createPermissionHandler(), [
    'geolocation',
    'notifications',
    'media',
    'clipboard-read',
    'fullscreen',
  ]);
  for (const [permission, decision] of decisions) {
    assert.equal(decision, false, `应拒绝 ${permission}`);
  }
});

test('白名单内的权限被允许，其余仍拒绝', () => {
  const handler = createPermissionHandler(['fullscreen', 'clipboard-read']);
  const decisions = collectDecisions(handler, [
    'fullscreen',
    'clipboard-read',
    'geolocation',
    'notifications',
  ]);
  assert.equal(decisions.get('fullscreen'), true);
  assert.equal(decisions.get('clipboard-read'), true);
  assert.equal(decisions.get('geolocation'), false);
  assert.equal(decisions.get('notifications'), false);
});

test('回调缺失时不抛错，非法白名单按空处理', () => {
  const handler = createPermissionHandler(null);
  assert.doesNotThrow(() => handler({}, 'geolocation'));
  let decision = null;
  handler({}, 'geolocation', (allowed) => { decision = allowed; });
  assert.equal(decision, false);
});

test('权限策略会安装到 session 上', () => {
  let installed = null;
  const session = { setPermissionRequestHandler: (handler) => { installed = handler; } };
  applyPermissionPolicy(session);
  assert.equal(typeof installed, 'function');
  let decision = null;
  const warn = console.warn;
  console.warn = () => {};
  try {
    installed({}, 'geolocation', (allowed) => { decision = allowed; });
  } finally {
    console.warn = warn;
  }
  assert.equal(decision, false);
});

test('无 session 时权限策略安全跳过', () => {
  assert.doesNotThrow(() => applyPermissionPolicy(undefined));
  assert.doesNotThrow(() => applyPermissionPolicy({}));
});

test('默认外链白名单为空，http(s) 外链一律拒绝', () => {
  for (const url of [
    'https://runninghub.cn/',
    'https://www.runninghub.ai/docs',
    'http://example.com/',
    'javascript:alert(1)',
    'file:///C:/Windows/System32/calc.exe',
    'not-a-url',
    '',
  ]) {
    assert.equal(isAllowedExternalUrl(url), false, `应拒绝 ${url}`);
  }
});

test('白名单精确匹配域名及其子域', () => {
  const allowlist = ['runninghub.cn', 'example.com'];
  assert.equal(isAllowedExternalUrl('https://runninghub.cn/console', allowlist), true);
  assert.equal(isAllowedExternalUrl('https://www.runninghub.cn/console', allowlist), true);
  assert.equal(isAllowedExternalUrl('https://docs.example.com/guide', allowlist), true);
  assert.equal(isAllowedExternalUrl('https://evil-example.com/', allowlist), false);
  assert.equal(isAllowedExternalUrl('https://runninghub.cn.evil.com/', allowlist), false);
  assert.equal(isAllowedExternalUrl('https://user:pass@runninghub.cn/', allowlist), false);
  assert.equal(isAllowedExternalUrl('ftp://runninghub.cn/', allowlist), false);
});
