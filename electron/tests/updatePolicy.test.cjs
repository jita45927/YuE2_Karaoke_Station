const assert = require('node:assert/strict');
const test = require('node:test');

const {
  compareVersions,
  formatBytes,
  isNewerVersion,
  isTrustedDownloadUrl,
  normalizeManifest,
  parseVersion,
  pickInstaller,
} = require('../updatePolicy.cjs');

test('解析语义化版本，容忍 v 前缀与构建元数据', () => {
  assert.deepEqual(parseVersion('1.0.0-dev.10'), {
    major: 1,
    minor: 0,
    patch: 0,
    prerelease: ['dev', '10'],
  });
  assert.ok(parseVersion('v1.2.3'));
  assert.ok(parseVersion('1.2.3+build.5'));
  for (const value of ['', '1.0', 'abc', '1.0.0.0', null, undefined, 123]) {
    assert.equal(parseVersion(value), null, `应拒绝 ${String(value)}`);
  }
});

test('版本比较遵循 semver 预发布规则', () => {
  assert.equal(compareVersions('1.0.0-dev.9', '1.0.0-dev.10'), -1);
  assert.equal(compareVersions('1.0.0-dev.10', '1.0.0-dev.10'), 0);
  assert.equal(compareVersions('v1.0.0', '1.0.0'), 0);
  assert.equal(compareVersions('1.0.0', '1.0.0-dev.10'), 1);
  assert.equal(compareVersions('1.0.1', '1.0.0'), 1);
  assert.equal(compareVersions('1.0.0-alpha', '1.0.0-alpha.1'), -1);
  assert.equal(compareVersions('1.0.0+build.1', '1.0.0+build.2'), 0);
  assert.equal(compareVersions('oops', '1.0.0'), 0);
});

test('isNewerVersion 只在新版本更高时返回 true', () => {
  assert.equal(isNewerVersion('1.0.0-dev.11', '1.0.0-dev.10'), true);
  assert.equal(isNewerVersion('1.0.0-dev.10', '1.0.0-dev.10'), false);
  assert.equal(isNewerVersion('1.0.0-dev.9', '1.0.0-dev.10'), false);
  assert.equal(isNewerVersion('bad', '1.0.0'), false);
});

test('清单校验：合法清单通过，空 installers 允许', () => {
  const result = normalizeManifest({
    version: '1.0.0',
    notes: '修复若干问题',
    released_at: '2026-12-12',
    installers: {},
  });
  assert.equal(result.ok, true);
  assert.equal(result.manifest.version, '1.0.0');
  assert.equal(result.manifest.notes, '修复若干问题');
  assert.deepEqual(result.manifest.installers, {});
});

test('清单校验：拒绝非法版本、缺失下载地址或校验值', () => {
  const sha = 'a'.repeat(64);
  assert.equal(normalizeManifest(null).ok, false);
  assert.equal(normalizeManifest([]).ok, false);
  assert.equal(normalizeManifest({ version: 'bad' }).ok, false);
  assert.equal(
    normalizeManifest({ version: '1.0.0', installers: { 'win32-x64': { sha256: sha, urls: [] } } }).ok,
    false,
  );
  assert.equal(
    normalizeManifest({ version: '1.0.0', installers: { 'win32-x64': { urls: ['https://gitee.com/a.exe'] } } }).ok,
    false,
  );
  assert.equal(
    normalizeManifest({ version: '1.0.0', installers: { 'win32-x64': { urls: ['https://gitee.com/a.exe'], sha256: 'abc' } } }).ok,
    false,
  );
});

test('清单校验会规范化安装包字段', () => {
  const sha = 'B'.repeat(64);
  const result = normalizeManifest({
    version: '1.0.0',
    installers: {
      'win32-x64': {
        name: ' setup.exe ',
        urls: ['https://gitee.com/asset'],
        sha256: sha,
        size: '1024',
      },
    },
  });
  assert.equal(result.ok, true);
  const asset = result.manifest.installers['win32-x64'];
  assert.equal(asset.name, 'setup.exe');
  assert.equal(asset.sha256, 'b'.repeat(64));
  assert.equal(asset.size, 1024);
});

test('按平台架构挑选安装包，找不到返回 null', () => {
  const manifest = {
    installers: {
      'win32-x64': { name: 'a.exe', urls: [], sha256: 'a'.repeat(64), size: 1 },
    },
  };
  assert.equal(pickInstaller(manifest, 'win32', 'x64').name, 'a.exe');
  assert.equal(pickInstaller(manifest, 'darwin', 'arm64'), null);
});

test('下载地址只允许 https 的 Gitee / GitHub', () => {
  assert.equal(isTrustedDownloadUrl('https://gitee.com/owner/repo/releases/download/v1/a.exe'), true);
  assert.equal(isTrustedDownloadUrl('https://github.com/owner/repo/releases/download/v1/a.exe'), true);
  for (const url of [
    'http://gitee.com/a.exe',
    'https://evil.example/a.exe',
    'https://gitee.com.evil.example/a.exe',
    'file:///C:/a.exe',
    'not-a-url',
  ]) {
    assert.equal(isTrustedDownloadUrl(url), false, `应拒绝 ${url}`);
  }
});

test('字节格式化用于界面展示', () => {
  assert.equal(formatBytes(0), '0 B');
  assert.equal(formatBytes(512), '512 B');
  assert.equal(formatBytes(1536), '1.5 KB');
  assert.equal(formatBytes(1024 * 1024), '1.0 MB');
});
