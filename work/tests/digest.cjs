// Независимая проверка публичного примера на стороне клиента.
const assert = require('node:assert/strict')
const { createHash } = require('node:crypto')
const { test } = require('node:test')
const example = require('../submit-v1.json')

function canonical(value) {
  if (Array.isArray(value)) return value.map(canonical)
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.keys(value).sort().map(k => [k, canonical(value[k])]))
  }
  return value
}

test('atrice.work/1.0 · канонический submit', () => {
  const { key, trace, attempt, digest, ...intent } = example
  const raw = JSON.stringify(canonical(intent))
  const hash = createHash('sha256').update(raw, 'utf8').digest('hex')
  assert.equal('sha256-v1:' + hash, digest)
})
