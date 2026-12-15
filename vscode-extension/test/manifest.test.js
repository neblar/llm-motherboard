const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const manifestPath = path.join(__dirname, '..', 'package.json');

test('manifest declares all packaged files', () => {
  const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
  for (const file of manifest.files) {
    assert.ok(fs.existsSync(path.join(path.dirname(manifestPath), file)), `missing ${file}`);
  }
});

test('manifest has required extension metadata', () => {
  const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
  assert.ok(manifest.name);
  assert.ok(manifest.publisher);
  assert.match(manifest.version, /^\d+\.\d+\.\d+$/);
  assert.equal(manifest.engines.vscode, '^1.101.0');
});

test('extension source parses', () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'extension.js'), 'utf8');
  assert.doesNotThrow(() => new Function(source));
});
