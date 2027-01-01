// Независимая проверка публичного примера на стороне клиента.
const assert = require('node:assert/strict')
const { createHash } = require('node:crypto')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { test } = require('node:test')
const example = require('../submit-v1.json')

function canonical(value) {
  if (Array.isArray(value)) return value.map(canonical)
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.keys(value).sort().map(k => [k, canonical(value[k])]))
  }
  return value
}

function fingerprint(intent) {
  const raw = JSON.stringify(canonical(intent))
  return 'sha256-v1:' + createHash('sha256').update(raw, 'utf8').digest('hex')
}

test('atrice.work/1.0 · канонический submit', () => {
  const { key, trace, attempt, digest, ...intent } = example
  assert.equal(fingerprint(intent), digest)
})

test('lifecycle/1 · выдачи, квитанции, отмена и доказательства из публичного примера', () => {
  const rows = readFileSync(join(__dirname, '../lifecycle-v1.jsonl'), 'utf8').trim().split('\n').map(JSON.parse)
  const receipts = new Map()
  const seen = new Set()
  let results = 0
  for (const { request, response, owner_fixture } of rows) {
    if (owner_fixture) continue
    seen.add(request.method)
    assert.equal(request.extension, 'lifecycle/1')
    if (!response.ok) {
      assert.equal(response.error, 'result_unavailable')
      continue
    }
    const data = response.result
    assert.equal(response.extension, request.extension)
    if (request.method === 'describe') continue
    for (const field of ['instance', 'epoch', 'subject']) assert.equal(response[field], request[field])
    if (request.method === 'prepare') {
      const { digest, ...view } = data
      assert.equal(fingerprint({ ...request, ...view, method: 'submit' }), digest)
    }
    if (['submit', 'requestCancel'].includes(request.method)) {
      const { key, trace, attempt, ...intent } = request
      if (request.method === 'submit') {
        assert.equal(intent.digest, data.digest)
        delete intent.digest
      } else {
        assert.equal(intent.digest, data.submit_digest)
      }
      assert.equal(fingerprint(intent), data.digest)
      if (receipts.has(key)) assert.deepEqual(data, receipts.get(key))
      receipts.set(key, data)
    }
    if (request.method === 'lookup') {
      assert.equal(request.for_method, data.kind)
      assert.equal(request.digest, data.digest)
      assert.deepEqual(data, receipts.get(request.key))
    }
    if (request.method === 'result') {
      const { proof_digest, ...facts } = data.report
      assert.equal(fingerprint(facts), proof_digest)
      for (const key of ['instance', 'epoch', 'subject', 'target', 'task', 'assignment', 'generation', 'fence', 'digest']) {
        assert.equal(facts[key], request[key])
      }
      assert.equal(request.if_version, data.snapshot.version)
      assert.equal(data.success, true)
      assert.equal(facts.outcome, 'done')
      assert.equal(facts.observed, 10)
      results++
    }
  }
  assert.equal(results, 1)
  assert.equal(seen.size, 7)
  assert.equal(receipts.size, 4)
})
