// SPDX-License-Identifier: MIT
// Run actual node-postgres against heap and encrypted DUGRES column tables.
'use strict'
const assert = require('node:assert/strict')
const fs = require('node:fs')
const { Client, Query, types } = require('pg')
const phase = name => process.stderr.write('DUGRES Node phase: ' + name + '\n')

function protocolChecks() {
  const { Parser } = require('pg-protocol/dist/parser')
  const i16 = number => { const value = Buffer.alloc(2); value.writeInt16BE(number); return value }
  const i32 = number => { const value = Buffer.alloc(4); value.writeInt32BE(number); return value }
  const frame = (code, body) => Buffer.concat([Buffer.from(code), i32(body.length + 4), body])
  const description = formats => frame('T', Buffer.concat([i16(formats.length), ...formats.map((format, index) =>
    Buffer.concat([Buffer.from('column' + index + '\0'), i32(0), i16(0), i32(25), i16(-1), i32(-1), i16(format)]))]))
  const row = fields => frame('D', Buffer.concat([i16(fields.length), ...fields.map(field => field === null ? i32(-1) :
    Buffer.concat([i32(Buffer.byteLength(field)), Buffer.from(field)]))]))
  const binary = Buffer.from([0, 127, 128, 255])
  const stream = Buffer.concat([description([0, 1, 1]), row(['DUGRES é 中 🙂', binary, null]), frame('s', Buffer.alloc(0)),
    row(['second', binary, null]), frame('C', Buffer.from('SELECT 2\0')), description([0]), row(['text again']), frame('Z', Buffer.from('I'))])
  for (let split = 0; split <= stream.length; split++) {
    const parser = new Parser()
    const rows = []
    const callback = message => { if (message.name === 'dataRow') rows.push(message.fields) }
    const first = Buffer.from(stream.subarray(0, split))
    const second = Buffer.from(stream.subarray(split))
    parser.parse(first, callback)
    parser.parse(second, callback)
    first.fill(0)
    second.fill(0)
    assert.deepEqual(rows, [['DUGRES é 中 🙂', binary, null], ['second', binary, null], ['text again']])
  }
  const parse = parts => { const parser = new Parser(); for (const part of parts) parser.parse(part, () => {}) }
  assert.throws(() => parse([description([1]), row([binary, binary])]), /RowDescription/)
  for (const reset of [frame('Z', Buffer.from('I')), frame('2', Buffer.alloc(0)), frame('n', Buffer.alloc(0))]) {
    const parser = new Parser()
    let received
    parser.parse(Buffer.concat([description([1]), reset, row(['legacy text'])]), message => {
      if (message.name === 'dataRow') received = message.fields
    })
    assert.deepEqual(received, ['legacy text'])
  }
  assert.throws(() => parse([description([2])]), /field format/)
  assert.throws(() => parse([description([1]), frame('D', Buffer.concat([i16(1), i32(-2)]))]), /field length/)
  assert.throws(() => parse([description([1]), frame('D', Buffer.concat([i16(1), i32(5), Buffer.from([1])]))]), /field length/)
  assert.throws(() => parse([description([1]), frame('D', Buffer.concat([i16(1), i32(-1), Buffer.from([1])]))]), /trailing bytes/)
  return { fragmented_mixed_format_frames_and_owned_buffers: true, malformed_counts_rejected_and_legacy_text_reset_preserved: true }
}

async function main() {
  const config = { host: '127.0.0.1', port: Number(process.env.PGPORT), user: 'node_app', database: 'node_fixture',
    password: fs.readFileSync(process.env.DUGRES_NODE_PASSWORD_FILE, 'utf8').trim(),
    ssl: { ca: fs.readFileSync(process.env.PGSSLROOTCERT), rejectUnauthorized: true }, connectionTimeoutMillis: 5000 }
  const checks = {}
  phase('authentication')
  for (const [name, altered] of [
    ['wrong_password', { password: 'invalid-acceptance-password' }],
    ['wrong_ca', { ssl: { ...config.ssl, ca: fs.readFileSync(process.env.DUGRES_NODE_WRONG_CA) } }],
    ['wrong_hostname', { ssl: { ...config.ssl, servername: 'invalid.dugres.test' } }],
  ]) {
    const invalid = new Client({ ...config, ...altered })
    try {
      let error
      try { await invalid.connect() } catch (failure) { error = failure }
      assert(error, name + ' unexpectedly connected')
      if (name === 'wrong_password') assert.equal(error.code, '28P01')
      else if (name === 'wrong_hostname') assert.equal(error.code, 'ERR_TLS_CERT_ALTNAME_INVALID')
      else assert(['UNABLE_TO_VERIFY_LEAF_SIGNATURE', 'SELF_SIGNED_CERT_IN_CHAIN', 'DEPTH_ZERO_SELF_SIGNED_CERT'].includes(error.code),
        'wrong CA did not fail certificate-chain verification')
      checks[name + '_rejected'] = true
    } finally { await invalid.end() }
  }
  const client = new Client(config)
  await client.connect()
  try {
    const state = (await client.query("SELECT ssl,current_setting('is_superuser') AS superuser,current_setting('dugres.enabled') AS offload FROM pg_stat_ssl WHERE pid=pg_backend_pid()" )).rows[0]
    assert.equal(state.ssl, true)
    assert.equal(state.superuser, 'off')
    assert.equal(state.offload, 'off')
    checks.verified_tls_non_superuser = true
    phase('typed_heap_and_colstore')
    const wanted = [
      ['1', '-9223372036854775808', '123456789012345678901234567890.12345678901234567890', '2000-01-01', Buffer.from([0, 127, 128, 255]), 'DUGRES é 中 🙂', null, '9999999999999999.99'],
      ['2', '9223372036854775807', '-0.00000000000000000001', '2400-01-01', Buffer.from([255, 128, 0]), 'second', 'value', '-1.28'],
      ['3', null, null, null, null, null, null, null],
      ['4', '0', 'NaN', 'infinity', Buffer.alloc(0), '', '', 'NaN'],
      ['5', '-1', 'Infinity', '-infinity', Buffer.from('00ff', 'hex'), 'special', null, '0.00'],
    ]
    for (const method of ['heap', 'colstore']) {
      const table = 'node_' + method
      await client.query(`CREATE TABLE ${table}(id bigint PRIMARY KEY,bound bigint,amount numeric,day date,payload bytea,label text,optional text,fixed numeric(18,2)) USING ${method}`)
      for (const values of wanted) {
        await client.query({ name: 'insert_' + method, text: `INSERT INTO ${table} VALUES($1,$2,$3,$4,$5,$6,$7,$8)`, values })
      }
      const rows = await client.query({ name: 'select_' + method,
        text: `SELECT id,bound,amount,day::text,payload,label,optional,fixed FROM ${table} WHERE id >= $1 ORDER BY id`, values: ['0'], rowMode: 'array' })
      assert.deepEqual(rows.rows, wanted)
      const prepared = await client.query('SELECT count(*)::int AS n FROM pg_prepared_statements WHERE name=$1 AND NOT from_sql', ['insert_' + method])
      assert.equal(prepared.rows[0].n, 1)
      await client.query('BEGIN')
      await client.query(`UPDATE ${table} SET label='committed' WHERE id=1`)
      await client.query('SAVEPOINT nested')
      await client.query(`DELETE FROM ${table} WHERE id=2`)
      await client.query('ROLLBACK TO nested')
      await client.query('COMMIT')
      await client.query('BEGIN')
      await client.query(`DELETE FROM ${table}`)
      await client.query('ROLLBACK')
      const after = await client.query(`SELECT count(*)::int AS n,min(label) FILTER(WHERE id=1) AS label FROM ${table}`)
      assert.equal(after.rows[0].n, wanted.length)
      assert.equal(after.rows[0].label, 'committed')
      await assert.rejects(client.query(`INSERT INTO ${table}(id) VALUES(1)`), { code: '23505' })
      assert.equal((await client.query('SELECT 1 AS one')).rows[0].one, 1)
    }
    checks.extended_prepared_text_results_exact_bigint_numeric_null = true
    checks.binary_bytea_parameters_utf8_dates_and_special_values = true
    checks.actual_heap_colstore_and_transactions_savepoints = true
    checks.duplicate_key_error_and_connection_reuse = true
    phase('cancellation')
    const backend = client.processID
    const query = new Query('SELECT pg_sleep(5)')
    const canceled = new Promise((resolve, reject) => {
      query.on('error', error => error.code === '57014' ? resolve() : reject(error))
      query.on('end', () => reject(new Error('Query was not canceled')))
    })
    client.query(query)
    const canceller = new Client({ ...config, ssl: false })
    // cancel() opens the Connection directly, without Client.connect()'s end
    // listener. PostgreSQL may close it before the target reports 57014.
    // Register before sending and observe that one real close; Client.end()
    // after it has fired can wait forever on this cancellation-only object.
    const cancelClosed = new Promise((resolve, reject) => {
      canceller.connection.once('end', resolve)
      canceller.connection.once('error', reject)
    })
    const timer = setTimeout(() => canceller.cancel(client, query), 150)
    let cancelDeadline
    const deadline = new Promise((_, reject) => {
      cancelDeadline = setTimeout(() => reject(new Error('Cancel request and connection close exceeded five seconds')), 5000)
    })
    try {
      await Promise.race([Promise.all([canceled, cancelClosed]), deadline])
    } finally {
      clearTimeout(timer)
      clearTimeout(cancelDeadline)
      canceller.connection.stream.destroy()
    }
    assert.equal((await client.query('SELECT 1 AS one')).rows[0].one, 1)
    assert.equal(client.processID, backend)
    checks.actual_cancel_request_and_same_backend_reuse = true
    checks.actual_cancel_connection_close_observed_before_teardown = true
    phase('binary_results_and_cached_formats')

    // The unmodified pinned protocol's failing bytes are retained separately.
    // This checked downstream build must preserve the exact binary wire data.
    const rawTypes = { getTypeParser(oid, format) { return format === 'binary' ? value => Buffer.from(value) : types.getTypeParser(oid, format) } }
    const binary = await client.query({ name: 'raw_binary_probe', text: "SELECT $1::bytea AS payload, $2::bigint AS bound",
      values: [Buffer.from([0, 127, 128, 255]), '-9223372036854775808'], binary: true, types: rawTypes })
    assert(binary.fields.every(field => field.format === 'binary'))
    const expected = ['007f80ff', '8000000000000000']
    const observed = [binary.rows[0].payload.toString('hex'), binary.rows[0].bound.toString('hex')]
    const binaryProbe = { status: JSON.stringify(observed) === JSON.stringify(expected) ? 'passed' : 'failed', expected_hex: expected, observed_hex: observed,
      scope: 'Actual downstream-patched binary result probe; exact arbitrary byte and int64 equality required' }
    assert.deepEqual(observed, expected)
    const held = Buffer.from(binary.rows[0].payload)
    const heldReference = binary.rows[0].payload
    const statement = 'SELECT $1::bytea AS payload,$2::bigint AS bound,$3::text AS label,NULL::text AS missing'
    for (const rowMode of [undefined, 'array']) {
      for (const format of [false, true, false, true]) {
        const result = await client.query({ name: 'cached_binary_transitions', text: statement,
          values: [Buffer.from([0, 127, 128, 255]), '-9223372036854775808', 'DUGRES é 中 🙂'], binary: format, rowMode,
          types: format ? rawTypes : undefined })
        assert(result.fields.every(field => field.format === (format ? 'binary' : 'text')))
        const row = rowMode === 'array' ? result.rows[0] : Object.values(result.rows[0])
        assert.deepEqual(row, format ? [Buffer.from(expected[0], 'hex'), Buffer.from(expected[1], 'hex'), Buffer.from('DUGRES é 中 🙂'), null] :
          [Buffer.from(expected[0], 'hex'), '-9223372036854775808', 'DUGRES é 中 🙂', null])
      }
    }
    const standard = await client.query({ name: 'standard_binary_int64_text', text: 'SELECT $1::bigint AS bound,$2::text AS label,NULL::text AS missing',
      values: ['-9223372036854775808', 'DUGRES é 中 🙂'], binary: true })
    assert.deepEqual(standard.rows[0], { bound: '-9223372036854775808', label: 'DUGRES é 中 🙂', missing: null })
    let suspensions = 0
    phase('suspended_binary_portal')
    const suspended = () => { suspensions++ }
    client.connection.on('portalSuspended', suspended)
    try {
      const batched = await client.query({ name: 'suspended_binary_portal',
        text: 'SELECT $1::bytea AS payload,$2::text AS label,NULL::text AS missing FROM generate_series(1,5)',
        values: [Buffer.from([0, 127, 128, 255]), 'DUGRES é 中 🙂'], binary: true, rowMode: 'array', types: rawTypes, rows: 2, query_timeout: 15000 })
      assert.equal(batched.rows.length, 5)
      assert(suspensions >= 2, 'The real server did not suspend the batched portal')
      for (const row of batched.rows) assert.deepEqual(row, [Buffer.from(expected[0], 'hex'), Buffer.from('DUGRES é 中 🙂'), null])
    } finally { client.connection.removeListener('portalSuspended', suspended) }
    // Force later large and fragmented network results, then read the retained
    // earlier buffer again to detect borrowed parser memory.
    phase('large_binary_retention')
    const large = await client.query({ name: 'large_binary_retention', text: "SELECT repeat('x',32768)::text AS pad FROM generate_series(1,64) WHERE $1::int=1", values: [1], binary: true })
    assert.equal(large.rows.length, 64)
    assert(large.rows.every(row => row.pad === 'x'.repeat(32768)))
    assert.deepEqual(heldReference, held)
    checks.actual_binary_bytea_int64_text_null_results = true
    checks.cached_prepared_object_array_and_format_transitions = true
    checks.retained_binary_buffers_after_later_large_results = true
    checks.actual_suspended_binary_portal_continuation = true
    Object.assign(checks, protocolChecks())
    phase('completed')
    console.log(JSON.stringify({ status: 'passed', scope: 'native downstream-patched node-postgres text/binary acceptance; bounded interoperability scope',
      checks, binary_result_probe: binaryProbe, automatic_velox_offloading: false }))
  } finally { await client.end() }
}
main().catch(error => { console.error('DUGRES node-postgres acceptance failed:', error.message); process.exitCode = 1 })
