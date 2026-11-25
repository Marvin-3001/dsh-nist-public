/**
 * Registration, runner-contract, and tool tests for the dsh-nist plugin.
 *
 * These run without the harness and without NIST: `apply` is driven with a stub
 * context, and the runner is driven against a temporary "runtime copy" with an
 * injected spawn. That lets the expensive-to-learn contracts be asserted exactly —
 * the two-level locator chain, the mandatory action word, and the rule that the
 * process exit code is never a completion signal — instead of only in a live run
 * against the real NIST installation.
 *
 * Run with: node tests/plugin.test.mjs
 */

import assert from 'node:assert/strict'
import { existsSync, mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'

import { apply, name as pluginName, inject } from '../lib/index.js'
import { NistBridge } from '../lib/bridge.js'
import {
  AUTOIMP_NAME, READY_NAME, RESULT_NAME, cleanTransient, probeWritable, readLocator,
  runSearch, stageLocator,
} from '../lib/runner.js'
import { buildTools, CHECK_TOOL_NAME, newParseRunId, PARSE_TOOL_NAME, SEARCH_TOOL_NAME } from '../lib/tools.js'

/** The three tools this plugin must contribute, in registration order. */
const EXPECTED_TOOLS = [CHECK_TOOL_NAME, SEARCH_TOOL_NAME, PARSE_TOOL_NAME]

/**
 * A throwaway runtime copy: a fake program plus the files the plugin expects.
 * @returns {{root: string, programPath: string, library: string, cleanup: () => void}}
 */
function makeRuntime() {
  const root = mkdtempSync(join(tmpdir(), 'dsh-nist-test-'))
  const programDir = join(root, 'runtime')
  const library = join(root, 'lib')
  mkdirSync(programDir)
  mkdirSync(library)
  for (const file of ['nistms.exe', 'nistms.ini', 'nistms32.dll', 'nistcmn.dll']) {
    writeFileSync(join(programDir, file), '')
  }
  writeFileSync(join(library, 'LIBSIGN.MSD'), 'sig')
  return {
    root,
    programPath: join(programDir, 'nistms.exe'),
    programDir,
    library,
    cleanup: () => rmSync(root, { recursive: true, force: true }),
  }
}

/**
 * A minimal deployment configuration pointing at a throwaway runtime copy.
 * @param {object} runtime - the result of makeRuntime.
 * @returns {object} the plugin config.
 */
function makeConfig(runtime) {
  return {
    programPath: runtime.programPath,
    workDir: runtime.programDir,
    iniPath: join(runtime.programDir, 'nistms.ini'),
    libraryDirs: [runtime.library],
    spectrumType: 'ei',
    topN: 10,
    searchTimeoutS: 2,
    graceMs: 100,
  }
}

/**
 * A stub context that records what the plugin registers.
 * @param {object} [overrides] - context members to replace.
 * @returns {object} the stub context.
 */
function makeContext(overrides = {}) {
  const registered = []
  const diagnostics = []
  let disposed = false
  const ctx = {
    logger: () => ({ info: (message) => diagnostics.push(message) }),
    tools: { register: (tool) => registered.push(tool) },
    subprocess: {
      spawn: () => ({ pid: 1, stdin: null, stdout: null, stderr: null, done: Promise.resolve({ exitCode: 0 }), terminate() {}, waitForExit: async () => {} }),
    },
    effect: (fn) => { fn()(() => { disposed = true }) },
    inject: (_deps, callback) => callback({
      effect: (factory) => factory(),
      skills: { register: () => () => {} },
    }),
    ...overrides,
  }
  return { ctx, registered, diagnostics, isDisposed: () => disposed }
}

// --------------------------------------------------------------------------- //
// Composition
// --------------------------------------------------------------------------- //

test('apply registers exactly the three NIST tools', () => {
  const runtime = makeRuntime()
  try {
    const { ctx, registered } = makeContext()
    apply(ctx, makeConfig(runtime))
    assert.deepEqual(registered.map((tool) => tool.name), EXPECTED_TOOLS)
  } finally {
    runtime.cleanup()
  }
})

test('the plugin declares the seams it needs and exports its name', () => {
  assert.equal(pluginName, 'dsh-nist')
  assert.deepEqual(inject, ['tools', 'subprocess'])
})

test('composition fails when required configuration is missing', () => {
  const runtime = makeRuntime()
  try {
    assert.throws(() => apply(makeContext().ctx, {}), /programPath is required/)
    assert.throws(
      () => apply(makeContext().ctx, { ...makeConfig(runtime), programPath: join(runtime.root, 'nope.exe') }),
      /does not exist/,
    )
    assert.throws(
      () => apply(makeContext().ctx, { ...makeConfig(runtime), libraryDirs: [] }),
      /libraryDirs is required/,
    )
    assert.throws(
      () => apply(makeContext().ctx, { ...makeConfig(runtime), spectrumType: 'nmr' }),
      /spectrumType must be one of/,
    )
  } finally {
    runtime.cleanup()
  }
})

test('composition rejects a workDir that is not the program directory', () => {
  const runtime = makeRuntime()
  try {
    // The automation reads its locator from the program directory, so a workDir anywhere
    // else writes it where nothing reads it and the search waits out its whole timeout —
    // and pointed at the real installation it would write into a read-only tree.
    assert.throws(
      () => apply(makeContext().ctx, { ...makeConfig(runtime), workDir: runtime.root }),
      /is not the directory programPath lives in/,
    )
  } finally {
    runtime.cleanup()
  }
})

test('composition rejects an iniPath outside the runtime copy', () => {
  const runtime = makeRuntime()
  try {
    // A profile validated from elsewhere is not the profile the search runs under.
    assert.throws(
      () => apply(makeContext().ctx, {
        ...makeConfig(runtime),
        iniPath: join(runtime.root, 'settings_EI.INI'),
      }),
      /is not the runtime copy's own nistms.ini/,
    )
  } finally {
    runtime.cleanup()
  }
})

test('composition rejects a same-directory INI that is not the runtime one', () => {
  const runtime = makeRuntime()
  try {
    // Every copy built by prepare-runtime.ps1 also holds settings_EI.INI /
    // settings_MSMS.INI / settings_PEP.INI (NIST's own saved profiles are plain
    // top-level files), and the automation opens only nistms.ini. Accepting one of those
    // reports a profile the search never runs under: every spectrum then returns
    // "No Hits found" with no error.
    writeFileSync(join(runtime.programDir, 'settings_EI.INI'), '')
    assert.throws(
      () => apply(makeContext().ctx, {
        ...makeConfig(runtime),
        iniPath: join(runtime.programDir, 'settings_EI.INI'),
      }),
      /is not the runtime copy's own nistms.ini/,
    )
  } finally {
    runtime.cleanup()
  }
})

test('composition accepts the runtime INI under the case the filesystem uses', () => {
  if (process.platform !== 'win32') return
  const runtime = makeRuntime()
  try {
    // `nistms.INI` and `nistms.ini` are one file on Windows; refusing it would turn a
    // spelling difference into a deployment error.
    const { ctx } = makeContext()
    apply(ctx, { ...makeConfig(runtime), iniPath: join(runtime.programDir, 'NISTMS.INI') })
  } finally {
    runtime.cleanup()
  }
})

test('composition rejects two profiles that share one runtime copy', () => {
  const runtime = makeRuntime()
  try {
    // One profile is one copy: the copy's own nistms.ini is what makes it a profile, so
    // two profiles on one copy cannot search different libraries — and the second one's
    // declared family would be a claim about a file it does not own.
    assert.throws(
      () => apply(makeContext().ctx, {
        defaultProfile: 'a',
        profiles: {
          a: profileOf(runtime, 'a', 'ei', 'mainlib'),
          b: profileOf(runtime, 'b', 'ei', 'mainlib'),
        },
      }),
      /both use workDir/,
    )
  } finally {
    runtime.cleanup()
  }
})

test('composition accepts the default iniPath derived from workDir', () => {
  const runtime = makeRuntime()
  try {
    // Omitting iniPath is the documented default and must stay valid.
    const { ctx } = makeContext()
    const config = makeConfig(runtime)
    delete config.iniPath
    apply(ctx, config)
  } finally {
    runtime.cleanup()
  }
})

test('composition rejects the launcher executable by name, with the reason', () => {
  const runtime = makeRuntime()
  try {
    const launcher = join(runtime.programDir, 'nistms$.exe')
    writeFileSync(launcher, '')
    assert.throws(
      () => apply(makeContext().ctx, { ...makeConfig(runtime), programPath: launcher }),
      /launcher for the single-instance/,
    )
  } finally {
    runtime.cleanup()
  }
})

test('composition fails fast on a missing interpreter path', () => {
  const runtime = makeRuntime()
  try {
    assert.throws(
      () => apply(makeContext().ctx, { ...makeConfig(runtime), pythonPath: join(runtime.root, 'no-python.exe') }),
      /pythonPath .* does not exist/,
    )
  } finally {
    runtime.cleanup()
  }
})

test('plugin disposal tears the bridge down', () => {
  const runtime = makeRuntime()
  try {
    const disposers = []
    const { ctx } = makeContext({
      // `ctx.effect` registers a disposer; the harness calls it on teardown.
      effect: (fn) => { disposers.push(fn()) },
    })
    apply(ctx, makeConfig(runtime))
    assert.equal(disposers.length, 1, 'the plugin must register exactly one disposer')
    assert.equal(typeof disposers[0], 'function')
    assert.doesNotThrow(() => disposers[0]())
  } finally {
    runtime.cleanup()
  }
})

// --------------------------------------------------------------------------- //
// The locator chain: the contract with NIST
// --------------------------------------------------------------------------- //

test('stageLocator writes a two-level chain with CRLF and the action word', () => {
  const runtime = makeRuntime()
  try {
    const query = join(runtime.root, 'query.msp')
    writeFileSync(query, 'Name: x\r\nNum Peaks: 1\r\n  50 100; \r\n')
    const specPath = join(runtime.programDir, 'spec.fil')

    const staged = stageLocator({ workDir: runtime.programDir, queryPath: query, specPath })

    // Level 1 holds the path of level 2 — never the spectrum path directly.
    const autoimpBytes = readFileSync(staged.autoimpPath)
    assert.equal(autoimpBytes.toString('latin1'), `${specPath}\r\n`)
    assert.ok(!autoimpBytes.toString('latin1').includes('query.msp'),
      'AUTOIMP.MSD must point at the second-level file, not at the spectrum')

    // Level 2 holds "<msp path> OVERWRITE"; the action word is mandatory.
    const specBytes = readFileSync(specPath)
    assert.equal(specBytes.toString('latin1'), `${query} OVERWRITE\r\n`)
    assert.ok(specBytes.toString('latin1').trim().endsWith('OVERWRITE'))

    // Every newline is CRLF, matching the format NIST's own writer emits.
    const loneLf = [...specBytes].some((byte, index) => byte === 0x0a && specBytes[index - 1] !== 0x0d)
    assert.equal(loneLf, false, 'the locator must not contain a bare LF')

    assert.deepEqual(readLocator(runtime.programDir).spec.trim(), `${query} OVERWRITE`)
  } finally {
    runtime.cleanup()
  }
})

test('probeWritable reports the directory state instead of throwing', () => {
  const runtime = makeRuntime()
  try {
    assert.deepEqual(probeWritable(runtime.programDir), { writable: true })
    const missing = join(runtime.root, 'absent')
    const result = probeWritable(missing)
    assert.equal(result.writable, false)
    assert.match(result.error, /ENOENT|not exist|no such file/i)
  } finally {
    runtime.cleanup()
  }
})

// --------------------------------------------------------------------------- //
// runSearch: the completion contract
// --------------------------------------------------------------------------- //

test('a search completes on SRCREADY.TXT even though the process never exits', async () => {
  const runtime = makeRuntime()
  try {
    const query = join(runtime.root, 'q.msp')
    writeFileSync(query, 'Name: x\r\n')
    let terminated = false
    let waited = false

    const outcome = await runSearch({
      programPath: runtime.programPath,
      workDir: runtime.programDir,
      queryPath: query,
      specPath: join(runtime.programDir, 'spec.fil'),
      searchTimeoutS: 5,
      graceMs: 50,
      // The program "runs" and writes the completion files, then stays alive — which
      // is what the real nistms.exe does. Completion must come from the file.
      spawn: () => {
        writeFileSync(join(runtime.programDir, READY_NAME), 'ok')
        writeFileSync(join(runtime.programDir, RESULT_NAME), 'Unknown: x   *No Hits found*\n')
        return {
          pid: 42,
          terminate: () => { terminated = true },
          waitForExit: async () => { waited = true },
        }
      },
      wait: async () => {},
      onDiagnostic: () => {},
    })

    assert.equal(outcome.resultPath, join(runtime.programDir, RESULT_NAME))
    assert.match(readFileSync(outcome.resultPath, 'latin1'), /No Hits found/)
    assert.ok(outcome.specLine.endsWith('OVERWRITE'))
    assert.equal(terminated, true, 'the instance must be released after the search')
    assert.equal(waited, true, 'and its exit must be awaited before the call returns')
  } finally {
    runtime.cleanup()
  }
})

test('a running process that never signals is a timeout, and the scene is preserved', async () => {
  const runtime = makeRuntime()
  try {
    const query = join(runtime.root, 'q.msp')
    writeFileSync(query, 'Name: x\r\n')
    let terminated = false
    let waited = false

    await assert.rejects(
      () => runSearch({
        programPath: runtime.programPath,
        workDir: runtime.programDir,
        queryPath: query,
        specPath: join(runtime.programDir, 'spec.fil'),
        searchTimeoutS: 0.01,
        spawn: () => ({
          pid: 7,
          terminate: () => { terminated = true },
          waitForExit: async () => { waited = true },
        }),
        wait: async () => {},
      }),
      (error) => {
        assert.equal(error.code, 'SEARCH_TIMEOUT')
        assert.match(error.message, /absorbs a new launch/)
        // The locator is deliberately left behind: it is how a human tells a slow
        // search from one stuck on a hidden dialog.
        assert.ok(existsSync(join(runtime.programDir, AUTOIMP_NAME)))
        assert.equal(error.extra.specLine.endsWith('OVERWRITE'), true)
        return true
      },
    )
    assert.equal(terminated, true)
    assert.equal(waited, true, 'termination must be awaited, not fire-and-forget')
  } finally {
    runtime.cleanup()
  }
})

test('a ready signal without a result file names the Automatic Search On cause', async () => {
  const runtime = makeRuntime()
  try {
    const query = join(runtime.root, 'q.msp')
    writeFileSync(query, 'Name: x\r\n')
    let terminated = false
    let waited = false
    await assert.rejects(
      () => runSearch({
        programPath: runtime.programPath,
        workDir: runtime.programDir,
        queryPath: query,
        specPath: join(runtime.programDir, 'spec.fil'),
        searchTimeoutS: 2,
        spawn: () => {
          writeFileSync(join(runtime.programDir, READY_NAME), 'ok')
          return {
            pid: 8,
            terminate: () => { terminated = true },
            waitForExit: async () => { waited = true },
          }
        },
        wait: async () => {},
      }),
      (error) => {
        assert.equal(error.code, 'NO_RESULT_FILE')
        assert.match(error.message, /Automatic Search On/)
        assert.match(error.message, /has been stopped/)
        return true
      },
    )
    // This exit used to skip termination entirely, leaving a resident nistms.exe
    // that made the plugin's own preflight refuse every later search.
    assert.equal(terminated, true, 'an exit without a result file must still stop the instance')
    assert.equal(waited, true, 'and must await the exit before reporting the failure')
  } finally {
    runtime.cleanup()
  }
})

test('a stale ready marker from a previous run cannot make a new run look complete', async () => {
  const runtime = makeRuntime()
  try {
    const query = join(runtime.root, 'q.msp')
    writeFileSync(query, 'Name: x\r\n')
    // Left over from an earlier search.
    writeFileSync(join(runtime.programDir, READY_NAME), 'stale')
    writeFileSync(join(runtime.programDir, RESULT_NAME), 'Unknown: old *No Hits found*\n')

    await assert.rejects(
      () => runSearch({
        programPath: runtime.programPath,
        workDir: runtime.programDir,
        queryPath: query,
        specPath: join(runtime.programDir, 'spec.fil'),
        searchTimeoutS: 0.01,
        spawn: () => ({ pid: 9, terminate: () => {}, waitForExit: async () => {} }),
        wait: async () => {},
      }),
      (error) => {
        assert.equal(error.code, 'SEARCH_TIMEOUT', 'the stale marker must have been cleared first')
        return true
      },
    )
  } finally {
    runtime.cleanup()
  }
})

test('missing inputs are rejected before anything is spawned', async () => {
  const runtime = makeRuntime()
  try {
    let spawned = false
    const spawn = () => { spawned = true; return { pid: 1, terminate: () => {}, waitForExit: async () => {} } }
    await assert.rejects(
      () => runSearch({
        programPath: join(runtime.root, 'nope.exe'),
        workDir: runtime.programDir,
        queryPath: join(runtime.root, 'nope.msp'),
        specPath: join(runtime.programDir, 'spec.fil'),
        searchTimeoutS: 1,
        spawn,
        wait: async () => {},
      }),
      /does not exist/,
    )
    assert.equal(spawned, false)
  } finally {
    runtime.cleanup()
  }
})

test('cleanTransient removes only the plugin\'s own files', () => {
  const runtime = makeRuntime()
  try {
    const specPath = join(runtime.programDir, 'spec.fil')
    writeFileSync(specPath, 'x')
    writeFileSync(join(runtime.programDir, AUTOIMP_NAME), 'x')
    writeFileSync(join(runtime.programDir, READY_NAME), 'x')
    // NIST's own state files must survive.
    writeFileSync(join(runtime.programDir, 'NISTMS20.WRN'), 'x')
    writeFileSync(join(runtime.programDir, '20272798.HLM'), 'x')

    cleanTransient(runtime.programDir, specPath)

    assert.equal(existsSync(join(runtime.programDir, AUTOIMP_NAME)), false)
    assert.equal(existsSync(join(runtime.programDir, READY_NAME)), false)
    assert.equal(existsSync(specPath), false)
    assert.equal(existsSync(join(runtime.programDir, 'NISTMS20.WRN')), true)
    assert.equal(existsSync(join(runtime.programDir, '20272798.HLM')), true)
  } finally {
    runtime.cleanup()
  }
})

// --------------------------------------------------------------------------- //
// Tool schemas and rendering
// --------------------------------------------------------------------------- //

test('every tool has a description, parameters, and a render function', () => {
  const runtime = makeRuntime()
  try {
    const { ctx, registered } = makeContext()
    apply(ctx, makeConfig(runtime))
    for (const tool of registered) {
      assert.equal(typeof tool.name, 'string')
      assert.ok(tool.description.length > 80, `${tool.name} needs a substantive description`)
      assert.equal(typeof tool.parameters, 'object')
      assert.equal(typeof tool.output.render, 'function')
      assert.equal(typeof tool.execute, 'function')
    }
  } finally {
    runtime.cleanup()
  }
})

test('the search tool lets the model express both spectrum types and a precursor', () => {
  const runtime = makeRuntime()
  try {
    const tools = buildTools(new NistBridge({ pythonDir: '.', graceMs: 1, requestTimeoutMs: 1, spawn: () => ({}) }), makeConfig(runtime), undefined, { spawn: () => ({}) })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    // defineTool compiles the declared parameters into a JSON Schema.
    assert.equal(search.parameters.type, 'object')
    const props = search.parameters.properties
    assert.deepEqual(props.spectrumType.enum, ['ei', 'msms'])
    assert.deepEqual(props.scanMode.enum, ['nearest', 'apex', 'window'])
    assert.ok(search.parameters.required.includes('source'))
    assert.ok(props.precursorMz, 'MS/MS needs a precursor parameter')
    assert.match(props.precursorMz.description, /never inferred|never guessed/)
  } finally {
    runtime.cleanup()
  }
})

test('render is bounded and names the artifacts rather than dumping them', () => {
  const runtime = makeRuntime()
  try {
    const tools = buildTools(new NistBridge({ pythonDir: '.', graceMs: 1, requestTimeoutMs: 1, spawn: () => ({}) }), makeConfig(runtime), undefined, { spawn: () => ({}) })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)

    const hits = search.output.render({}, {
      summary: {
        hitCount: 2,
        noHits: false,
        recognized: true,
        topHits: [
          { rank: 1, name: 'Example compound', match: 800, cas: '888-88-0' },
          { rank: 2, name: 'other', match: 553 },
        ],
      },
      query: { source: 'sample.csv' },
      paths: { hits: 'C:/out/hits.csv', report: 'C:/out/report.md' },
    })
    const text = hits[0].text
    assert.match(text, /Example compound/)
    assert.match(text, /2 hit\(s\)/)
    assert.match(text, /hits\.csv/)

    const none = search.output.render({}, {
      summary: { hitCount: 0, noHits: true, recognized: true, topHits: [] },
      query: { source: 'sample.csv' },
    })
    assert.match(none[0].text, /no hits/)

    // A huge payload must be truncated rather than rendered in full.
    const big = search.output.render({}, {
      summary: { hitCount: 1, noHits: false, recognized: true, topHits: [{ name: 'x' }] },
      query: { source: 's' },
      filler: 'y'.repeat(20000),
    })
    assert.match(big[0].text, /truncated/)
  } finally {
    runtime.cleanup()
  }
})

test('a failing preflight stops the search before NIST is launched', async () => {
  const runtime = makeRuntime()
  try {
    // A stub bridge whose preflight reports a profile mismatch, which is the POC
    // failure that returns "No Hits found" for everything with no error at all.
    const calls = []
    const bridge = {
      withSearchSlot: (work) => work(bridge),
      prepareQuery: async (args) => {
        calls.push(['prepareQuery', args])
        return {
          runId: 'r1',
          queryPath: join(runtime.root, 'q.msp'),
          hitsPath: join(runtime.root, 'hits.csv'),
          reportPath: join(runtime.root, 'report.md'),
          snapshotPath: join(runtime.root, 'snap.json'),
          snapshot: {},
          query: { source: args.source },
          topPeaks: [],
          warnings: [],
        }
      },
      preflight: async () => ({
        ok: false,
        checks: [{ name: 'profile', status: 'fail', detail: 'Mode mismatch', fix: 'copy the EI profile' }],
        profile: {},
      }),
      finalize: async () => { calls.push(['finalize']); return { summary: {} } },
    }
    let spawned = false
    const tools = buildTools(bridge, makeConfig(runtime), undefined, {
      spawn: () => { spawned = true; return { pid: 1 } },
    })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)

    await assert.rejects(
      () => search.execute({ source: 'x.csv' }, { signal: undefined }),
      (error) => {
        assert.match(error.message, /refusing to search/)
        assert.match(error.message, /Mode mismatch/)
        assert.match(error.message, /copy the EI profile/)
        assert.equal(error.preflight.checks[0].status, 'fail')
        return true
      },
    )
    assert.equal(spawned, false, 'NIST must not be launched when preflight fails')
    assert.deepEqual(calls.map((entry) => entry[0]), ['prepareQuery'], 'finalize must not run either')
  } finally {
    runtime.cleanup()
  }
})

test('a missing profile library is a distinct LIBRARY_MISSING failure', async () => {
  const runtime = makeRuntime()
  try {
    let spawned = false
    let finalized = false
    const bridge = {
      withSearchSlot: (work) => work(bridge),
      prepareQuery: async () => ({
        runId: 'r-lib',
        queryPath: join(runtime.root, 'q.msp'),
        hitsPath: join(runtime.root, 'hits.csv'),
        reportPath: join(runtime.root, 'report.md'),
        snapshotPath: join(runtime.root, 'snap.json'),
        resultCopyPath: join(runtime.root, 'result.txt'),
        snapshot: {},
        query: { source: 'x.csv' },
        topPeaks: [],
        warnings: [],
      }),
      preflight: async () => ({
        ok: false,
        checks: [{
          name: 'libraries',
          status: 'fail',
          detail: "'D:/NIST/hr' is not a directory",
          fix: 'correct libraryDirs in the plugin config',
        }],
        profile: {},
      }),
      finalize: async () => { finalized = true; return { summary: {} } },
    }
    const tools = buildTools(bridge, makeConfig(runtime), undefined, {
      spawn: () => { spawned = true; return { pid: 1 } },
    })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    await assert.rejects(
      () => search.execute({ source: 'x.csv' }, { signal: undefined }),
      (error) => {
        assert.equal(error.code, 'LIBRARY_MISSING')
        assert.match(error.message, /not a directory/)
        assert.match(error.message, /profile library is missing/)
        return true
      },
    )
    assert.equal(spawned, false)
    assert.equal(finalized, false)
  } finally {
    runtime.cleanup()
  }
})

test('the search schema exposes allowSparse and names the refusal it overrides', () => {
  const runtime = makeRuntime()
  try {
    const bridge = stubSearchBridge(runtime).bridge
    const tools = buildTools(bridge, makeConfig(runtime), undefined, { spawn: () => ({}) })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    // A peak-count threshold cannot be expressed in the schema DSL, but the parameter that
    // overrides the refusal must be advertised, or the caller can never discover it.
    // `defineTool` compiles the declared parameters into a JSON Schema.
    const declared = search.parameters.properties.allowSparse
    assert.equal(declared.type, 'boolean')
    assert.match(declared.description, /SPECTRUM_TOO_SPARSE/)
    assert.match(declared.description, /1-4 peaks/)
    assert.match(search.description, /SPECTRUM_TOO_SPARSE/)
  } finally {
    runtime.cleanup()
  }
})

test('a dry run forwards preview and allowSparse to the worker', async () => {
  const runtime = makeRuntime()
  try {
    const stub = stubSearchBridge(runtime)
    const tools = buildTools(stub.bridge, makeConfig(runtime), undefined, { spawn: () => ({ pid: 1 }) })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    await search.execute({ source: 'x.csv', dryRun: true, allowSparse: true }, { signal: undefined })

    const prepared = stub.calls.find((call) => call[0] === 'prepareQuery')
    // A preview must tell the worker it is one: otherwise a 1-peak spectrum would be refused and
    // the dry run could never show what auto would have chosen. And the escape that was passed
    // has to reach the worker, which is what records it in the snapshot.
    assert.equal(prepared[1].preview, true)
    assert.equal(prepared[1].allowSparse, true)
  } finally {
    runtime.cleanup()
  }
})

test('methodJson reaches the worker so the report can cite the method', async () => {
  const runtime = makeRuntime()
  try {
    const stub = stubSearchBridge(runtime)
    const tools = buildTools(stub.bridge, makeConfig(runtime), undefined, { spawn: () => ({ pid: 1 }) })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    await search.execute(
      { source: 'x.csv', dryRun: true, methodJson: 'C:/data/sample.method.json' },
      { signal: undefined },
    )

    const prepared = stub.calls.find((call) => call[0] === 'prepareQuery')
    // 参数进了 schema 还不够：execute 的白名单漏掉就到不了 worker（S7 在 dsh-ms 踩过一次）。
    assert.equal(search.parameters.properties.methodJson.type, 'string')
    assert.equal(prepared[1].methodJson, 'C:/data/sample.method.json')
  } finally {
    runtime.cleanup()
  }
})

test('a real search sends preview:false and does not invent allowSparse', async () => {
  const runtime = makeRuntime()
  try {
    const stub = stubSearchBridge(runtime, {
      preflight: {
        ok: false,
        checks: [{ name: 'auto-search', status: 'fail', detail: 'Automatic Search Off', fix: 'turn it on' }],
        profile: {},
      },
    })
    const tools = buildTools(stub.bridge, makeConfig(runtime), undefined, { spawn: () => ({ pid: 1 }) })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    // The failing preflight stops the run after prepareQuery, which is all this case needs.
    await assert.rejects(() => search.execute({ source: 'x.csv' }, { signal: undefined }))

    const prepared = stub.calls.find((call) => call[0] === 'prepareQuery')
    assert.equal(prepared[1].preview, false, 'only a dry run may claim to be a preview')
    assert.equal(prepared[1].allowSparse, false, 'the escape is never assumed')
  } finally {
    runtime.cleanup()
  }
})

test('a marker that cannot be cleared stops the search instead of reusing it', async () => {
  const runtime = makeRuntime()
  try {
    const query = join(runtime.root, 'q.msp')
    writeFileSync(query, 'Name: x\r\n')
    // A non-empty directory where SRCRESLT.TXT belongs: deletion cannot succeed, which is
    // the shape of "another process holds the file open" without needing a real locker.
    mkdirSync(join(runtime.programDir, RESULT_NAME))
    writeFileSync(join(runtime.programDir, RESULT_NAME, 'occupied'), 'x')

    let spawned = false
    await assert.rejects(
      () => runSearch({
        programPath: runtime.programPath,
        workDir: runtime.programDir,
        queryPath: query,
        specPath: join(runtime.programDir, 'spec.fil'),
        searchTimeoutS: 0.05,
        spawn: () => {
          spawned = true
          return { pid: 4, terminate: () => {}, waitForExit: async () => {} }
        },
        wait: async () => {},
      }),
      (error) => {
        assert.equal(error.code, 'STALE_MARKER')
        assert.match(error.message, /earlier run|still present/)
        return true
      },
    )
    assert.equal(
      spawned, false,
      'a search must not start while an earlier run\'s marker is still readable',
    )
  } finally {
    runtime.cleanup()
  }
})

test('a failed finalize keeps the raw result instead of deleting the only copy', async () => {
  const runtime = makeRuntime()
  try {
    const queryPath = join(runtime.root, 'q.msp')
    writeFileSync(queryPath, 'Name: x\r\nNum Peaks: 1\r\n  50 100; \r\n')
    const resultPath = join(runtime.programDir, RESULT_NAME)

    const bridge = {
      withSearchSlot: (work) => work(bridge),
      prepareQuery: async () => ({
        runId: 'r7',
        queryPath,
        hitsPath: join(runtime.root, 'hits.csv'),
        reportPath: join(runtime.root, 'report.md'),
        snapshotPath: join(runtime.root, 'snap.json'),
        snapshot: { runId: 'r7' },
        query: { source: 'x.csv' },
        topPeaks: [],
        warnings: [],
      }),
      preflight: async () => ({ ok: true, checks: [], profile: { Mode: '1', Type: '1' } }),
      finalize: async () => { throw new Error('disk full while writing the hit table') },
    }
    const tools = buildTools(bridge, makeConfig(runtime), undefined, {
      spawn: () => {
        writeFileSync(join(runtime.programDir, READY_NAME), 'ok')
        writeFileSync(resultPath, 'Unknown: x *No Hits found*\n')
        return { pid: 2, terminate() {}, waitForExit: async () => {} }
      },
    })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)

    let caught = null
    try {
      await search.execute({ source: 'x.csv' }, { signal: undefined })
    } catch (error) {
      caught = error
    }

    assert.ok(caught, 'the search must fail when finalize fails')
    assert.match(caught.message, /disk full/)
    assert.equal(
      existsSync(resultPath), true,
      'NIST\'s own output must survive a finalize failure: with no archive it is the only copy',
    )
    // The failure must name the material needed to re-parse or reproduce the run.
    assert.equal(caught.extra.resultPath, resultPath)
    assert.equal(caught.extra.queryPath, queryPath)
    assert.equal(caught.extra.runId, 'r7')
  } finally {
    runtime.cleanup()
  }
})

test('a search cancelled before it starts launches nothing', async () => {
  const runtime = makeRuntime()
  try {
    const query = join(runtime.root, 'q.msp')
    writeFileSync(query, 'Name: x\r\n')
    const controller = new AbortController()
    controller.abort()
    let spawned = false
    const started = Date.now()

    await assert.rejects(
      () => runSearch({
        programPath: runtime.programPath,
        workDir: runtime.programDir,
        queryPath: query,
        specPath: join(runtime.programDir, 'spec.fil'),
        searchTimeoutS: 30,          // must not be waited out
        signal: controller.signal,
        spawn: () => {
          spawned = true
          return { pid: 3, terminate: () => {}, waitForExit: async () => {} }
        },
        wait: async () => {},
      }),
      (error) => {
        assert.equal(error.code, 'ABORTED')
        // A process that never started must not be described as "stopped".
        assert.match(error.message, /no NIST instance was launched/)
        return true
      },
    )
    assert.equal(spawned, false, 'a cancelled search must not launch NIST')
    assert.ok(Date.now() - started < 1000, 'cancellation must not wait for the search timeout')
  } finally {
    runtime.cleanup()
  }
})

test('a search cancelled while waiting stops the instance and stops holding the slot', async () => {
  const runtime = makeRuntime()
  try {
    const query = join(runtime.root, 'q.msp')
    writeFileSync(query, 'Name: x\r\n')
    const controller = new AbortController()
    let terminated = false
    let waited = false
    let calls = 0

    await assert.rejects(
      () => runSearch({
        programPath: runtime.programPath,
        workDir: runtime.programDir,
        queryPath: query,
        specPath: join(runtime.programDir, 'spec.fil'),
        searchTimeoutS: 30,          // the abort must cut this short
        signal: controller.signal,
        spawn: () => ({
          pid: 4,
          terminate: () => { terminated = true },
          waitForExit: async () => { waited = true },
        }),
        // NIST never signals in this stub; the caller cancels on the third poll.
        wait: async () => {
          calls += 1
          if (calls === 3) controller.abort()
        },
      }),
      (error) => {
        assert.equal(error.code, 'ABORTED')
        assert.match(error.message, /has been stopped/)
        return true
      },
    )
    assert.equal(terminated, true, 'the instance must be stopped when the call is cancelled')
    assert.equal(waited, true, 'and its exit awaited before the slot is released')
  } finally {
    runtime.cleanup()
  }
})

test('a passing preflight with warnings carries them into the report snapshot', async () => {
  const runtime = makeRuntime()
  try {
    // prepareQuery is stubbed, so the query file it claims to have written must
    // exist for the runner's own precondition check to pass.
    const queryPath = join(runtime.root, 'q.msp')
    writeFileSync(queryPath, 'Name: x\r\nNum Peaks: 1\r\n  50 100; \r\n')

    let finalized = null
    const bridge = {
      withSearchSlot: (work) => work(bridge),
      prepareQuery: async () => ({
        runId: 'r2',
        queryPath,
        hitsPath: join(runtime.root, 'hits.csv'),
        reportPath: join(runtime.root, 'report.md'),
        snapshotPath: join(runtime.root, 'snap.json'),
        snapshot: { runId: 'r2' },
        query: { source: 'x.csv' },
        topPeaks: [],
        warnings: ['query warning'],
      }),
      // The worker serializes the report: `checks` is all we get to read.
      preflight: async () => ({
        ok: true,
        checks: [{ name: 'hit-ceiling', status: 'warn', detail: 'at most 2 hits', fix: 'raise it' }],
        profile: { Mode: '1', Type: '1' },
      }),
      finalize: async (args) => {
        finalized = args
        return { summary: { hitCount: 1, recognized: true, topHits: [{ name: 'x', match: 1 }] } }
      },
    }
    const tools = buildTools(bridge, makeConfig(runtime), undefined, {
      spawn: () => {
        writeFileSync(join(runtime.programDir, READY_NAME), 'ok')
        writeFileSync(join(runtime.programDir, RESULT_NAME), 'Unknown: x *No Hits found*\n')
        return { pid: 2, terminate() {}, waitForExit: async () => {} }
      },
    })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    const value = await search.execute({ source: 'x.csv' }, { signal: undefined })

    assert.equal(value.summary.hitCount, 1)
    assert.ok(finalized, 'finalize must run after a successful search')
    assert.deepEqual(finalized.warnings, ['query warning', 'hit-ceiling: at most 2 hits'])
    assert.equal(finalized.snapshot.profile.Mode, '1')
    assert.equal(finalized.paths.result, join(runtime.programDir, RESULT_NAME))
    assert.equal(
      existsSync(join(runtime.programDir, RESULT_NAME)), false,
      'once the result is archived it is removed from the runtime copy',
    )
  } finally {
    runtime.cleanup()
  }
})

test('the check tool and parse tool describe themselves without searching', () => {
  const runtime = makeRuntime()
  try {
    const tools = buildTools(new NistBridge({ pythonDir: '.', graceMs: 1, requestTimeoutMs: 1, spawn: () => ({}) }), makeConfig(runtime), undefined, { spawn: () => ({}) })
    const check = tools.find((tool) => tool.name === CHECK_TOOL_NAME)
    const parse = tools.find((tool) => tool.name === PARSE_TOOL_NAME)
    assert.match(check.description, /without searching/)
    assert.deepEqual(check.parameters.properties.spectrumType.enum, ['ei', 'msms'])
    assert.match(parse.description, /never starts NIST/)
    assert.ok(parse.parameters.required.includes('resultPath'))
  } finally {
    runtime.cleanup()
  }
})

// --------------------------------------------------------------------------- //
// The unified output directory
// --------------------------------------------------------------------------- //

/**
 * Run `nist_hits` once and report what it told the worker to write.
 *
 * The parse tool is used because it resolves the output directory through the same
 * `outputDirArg` the search uses, and reaches `finalize` without starting NIST.
 * @param {object} config - the plugin configuration.
 * @param {object} args - the tool arguments.
 * @param {string} workspace - the session workspace the call belongs to.
 * @returns {Promise<object>} the arguments `finalize` received.
 */
async function parseInto(config, args, workspace) {
  let captured = null
  const bridge = { finalize: async (value) => { captured = value; return { summary: {} } } }
  const tools = buildTools(bridge, config, undefined, { spawn: () => ({}) })
  const parse = tools.find((tool) => tool.name === PARSE_TOOL_NAME)
  await parse.execute(args, { agent: { session: { header: { cwd: workspace } } } })
  assert.ok(captured, 'finalize must be called')
  return captured
}

test('the default output directory is the session workspace, under output/dsh-nist', async () => {
  const runtime = makeRuntime()
  const workspace = mkdtempSync(join(tmpdir(), 'dsh-nist-workspace-'))
  try {
    const captured = await parseInto(makeConfig(runtime), { resultPath: 'C:/in/SRCRESLT.TXT' }, workspace)
    const root = join(workspace, 'output', 'dsh-nist')
    assert.equal(captured.paths.hits, join(root, 'hits', `${captured.runId}.hits.csv`))
    assert.equal(captured.paths.report, join(root, 'reports', `${captured.runId}.report.md`))
    // No plugin-named level is added on top of the directory the tool layer resolved.
    assert.ok(!captured.paths.report.includes(join('dsh-nist', 'nist')))
  } finally {
    rmSync(workspace, { recursive: true, force: true })
    runtime.cleanup()
  }
})

test('an explicit outputDir wins, a relative one anchors, and a pinned one outranks the default', async () => {
  const runtime = makeRuntime()
  const workspace = mkdtempSync(join(tmpdir(), 'dsh-nist-workspace-'))
  try {
    const config = makeConfig(runtime)
    const explicit = await parseInto(config, { resultPath: 'C:/in/SRCRESLT.TXT', outputDir: 'D:/elsewhere' }, workspace)
    assert.ok(explicit.paths.hits.startsWith(join('D:/elsewhere', 'hits')))

    const relative = await parseInto(config, { resultPath: 'C:/in/SRCRESLT.TXT', outputDir: 'derived' }, workspace)
    assert.ok(relative.paths.hits.startsWith(join(workspace, 'derived', 'hits')))

    // A deployment-pinned directory replaces the session workspace, it does not stack under it.
    let captured = null
    const bridge = { finalize: async (value) => { captured = value; return { summary: {} } } }
    const pinned = join(runtime.root, 'pinned')
    const tools = buildTools(bridge, config, pinned, { spawn: () => ({}) })
    await tools
      .find((tool) => tool.name === PARSE_TOOL_NAME)
      .execute({ resultPath: 'C:/in/SRCRESLT.TXT' }, {
        agent: { session: { header: { cwd: workspace } } },
      })
    assert.ok(captured.paths.hits.startsWith(join(pinned, 'hits')))
  } finally {
    rmSync(workspace, { recursive: true, force: true })
    runtime.cleanup()
  }
})

// --------------------------------------------------------------------------- //
// Profiles and data-driven selection
// --------------------------------------------------------------------------- //

/**
 * One named profile around a throwaway runtime copy.
 * @param {object} runtime - result of makeRuntime.
 * @param {string} name - profile name.
 * @param {string} spectrumType - ei or msms.
 * @param {string} [family] - library family.
 * @returns {object} the profile config.
 */
function profileOf(runtime, name, spectrumType, family = undefined) {
  return {
    spectrumType,
    ...(family === undefined ? {} : { libraryFamily: family }),
    programPath: runtime.programPath,
    workDir: runtime.programDir,
    libraryDirs: [runtime.library],
    topN: 10,
  }
}

/**
 * A two-profile deployment (EI + one Tandem family).
 * @param {object} ei - EI runtime.
 * @param {object} msms - Tandem runtime.
 * @returns {object} the plugin config.
 */
function makeProfilesConfig(ei, msms) {
  return {
    defaultProfile: 'ei-mainlib',
    profiles: {
      'ei-mainlib': profileOf(ei, 'ei-mainlib', 'ei', 'mainlib'),
      'msms-hr': profileOf(msms, 'msms-hr', 'msms', 'hr'),
    },
    searchTimeoutS: 2,
    graceMs: 100,
  }
}

/**
 * A bridge stub that records calls and can return an inference or a refusal.
 * @param {object} runtime - a runtime whose root receives the fake query paths.
 * @param {object} [options] - inference / refusal / preflight overrides.
 * @returns {{bridge: object, calls: object[], spawned: () => boolean, markSpawned: () => void}} the stub.
 */
function stubSearchBridge(runtime, options = {}) {
  const calls = []
  let spawned = false
  const bridge = {
    withSearchSlot: (work) => work(bridge),
    prepareQuery: async (args) => {
      calls.push(['prepareQuery', args])
      if (options.prepareError !== undefined) throw options.prepareError
      return {
        runId: 'r-auto',
        queryPath: join(runtime.root, 'q.msp'),
        hitsPath: join(runtime.root, 'hits.csv'),
        reportPath: join(runtime.root, 'report.md'),
        snapshotPath: join(runtime.root, 'snap.json'),
        resultCopyPath: join(runtime.root, 'result.txt'),
        snapshot: { runId: 'r-auto', spectrumType: args.spectrumType },
        inference: options.inference ?? null,
        query: {
          source: args.source,
          spectrumType: args.spectrumType,
          ...(options.acquisition === undefined ? {} : { acquisition: options.acquisition }),
        },
        topPeaks: [],
        warnings: [],
      }
    },
    preflight: async (args) => {
      calls.push(['preflight', args])
      return options.preflight ?? { ok: true, checks: [], profile: {} }
    },
    finalize: async () => { calls.push(['finalize']); return { summary: {} } },
  }
  return { bridge, calls, spawned: () => spawned, markSpawned: () => { spawned = true } }
}

test('composition accepts a profiles map and registers the tools', () => {
  const ei = makeRuntime()
  const msms = makeRuntime()
  try {
    const { ctx, registered } = makeContext()
    apply(ctx, makeProfilesConfig(ei, msms))
    assert.deepEqual(registered.map((tool) => tool.name), EXPECTED_TOOLS)
  } finally {
    ei.cleanup()
    msms.cleanup()
  }
})

test('composition rejects profiles combined with top-level paths', () => {
  const ei = makeRuntime()
  const msms = makeRuntime()
  try {
    assert.throws(
      () => apply(makeContext().ctx, { ...makeProfilesConfig(ei, msms), programPath: ei.programPath }),
      /cannot be combined/,
    )
  } finally {
    ei.cleanup()
    msms.cleanup()
  }
})

test('composition rejects the reserved auto profile name', () => {
  const ei = makeRuntime()
  try {
    assert.throws(
      () => apply(makeContext().ctx, { profiles: { auto: profileOf(ei, 'auto', 'ei', 'mainlib') } }),
      /reserved profile name/,
    )
  } finally {
    ei.cleanup()
  }
})

test('composition requires defaultProfile when several profiles are configured', () => {
  const ei = makeRuntime()
  const msms = makeRuntime()
  try {
    const config = makeProfilesConfig(ei, msms)
    delete config.defaultProfile
    assert.throws(() => apply(makeContext().ctx, config), /defaultProfile is required/)
  } finally {
    ei.cleanup()
    msms.cleanup()
  }
})

test("an explicit profile runs against that profile's runtime and spectrum type", async () => {
  const ei = makeRuntime()
  const msms = makeRuntime()
  try {
    const stub = stubSearchBridge(msms)
    const tools = buildTools(stub.bridge, makeProfilesConfig(ei, msms), undefined, {
      spawn: () => { stub.markSpawned(); return { pid: 1 } },
    })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    const value = await search.execute(
      { source: 'x.mzML', profile: 'msms-hr', dryRun: true },
      { signal: undefined },
    )
    assert.equal(value.dryRun, true)
    assert.equal(value.profile.name, 'msms-hr')
    assert.equal(stub.calls[0][1].spectrumType, 'msms')
    assert.equal(stub.calls[1][1].programPath, msms.programPath)
    assert.equal(stub.calls[1][1].profileName, 'msms-hr')
    assert.equal(stub.spawned(), false, 'dryRun must not launch NIST')
  } finally {
    ei.cleanup()
    msms.cleanup()
  }
})

test('a dry run exposes the acquisition facts the worker read', async () => {
  const ei = makeRuntime()
  const msms = makeRuntime()
  try {
    const acquisition = {
      ionization: ['electron ionization'],
      analyzers: ['quadrupole'],
      instrumentModels: ['SingleQuadrupole'],
      sourceFiles: [{ id: 'SF1', name: 'MSScan.bin' }],
      defaultSourceFile: 'MSScan.bin',
    }
    const stub = stubSearchBridge(ei, { acquisition })
    const tools = buildTools(stub.bridge, makeProfilesConfig(ei, msms), undefined, {
      spawn: () => ({ pid: 1 }),
    })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    const value = await search.execute(
      { source: 'x.mzML', profile: 'ei-mainlib', dryRun: true },
      { signal: undefined },
    )

    // The header is read for every spectrum type; the dry run must show it, otherwise
    // "what did it read from the file" is only answerable after a real search.
    assert.deepEqual(value.query.acquisition, acquisition)
  } finally {
    ei.cleanup()
    msms.cleanup()
  }
})

test('spectrumType is refused when more than one profile has it', async () => {
  const ei = makeRuntime()
  const hr = makeRuntime()
  const lr = makeRuntime()
  try {
    const config = {
      defaultProfile: 'ei-mainlib',
      profiles: {
        'ei-mainlib': profileOf(ei, 'ei-mainlib', 'ei', 'mainlib'),
        'msms-hr': profileOf(hr, 'msms-hr', 'msms', 'hr'),
        'msms-lr': profileOf(lr, 'msms-lr', 'msms', 'lr'),
      },
    }
    const tools = buildTools(stubSearchBridge(ei).bridge, config, undefined, { spawn: () => ({}) })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    await assert.rejects(
      () => search.execute({ source: 'x.mzML', spectrumType: 'msms' }, { signal: undefined }),
      (error) => {
        assert.equal(error.code, 'PROFILE_AMBIGUOUS')
        assert.match(error.message, /msms-hr/)
        assert.match(error.message, /msms-lr/)
        return true
      },
    )
  } finally {
    ei.cleanup()
    hr.cleanup()
    lr.cleanup()
  }
})

test('auto selects the profile the inference names', async () => {
  const ei = makeRuntime()
  const msms = makeRuntime()
  try {
    const stub = stubSearchBridge(msms, {
      inference: { verdict: 'msms', spectrumType: 'msms', libraryFamily: 'hr', confidence: 'supported' },
    })
    const tools = buildTools(stub.bridge, makeProfilesConfig(ei, msms), undefined, { spawn: () => ({}) })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    const value = await search.execute(
      { source: 'x.mzML', profile: 'auto', dryRun: true },
      { signal: undefined },
    )
    assert.equal(value.profile.name, 'msms-hr')
    assert.equal(value.inference.libraryFamily, 'hr')
    assert.equal(stub.calls[0][1].spectrumType, 'auto')
    assert.equal(stub.calls[1][1].programPath, msms.programPath)
  } finally {
    ei.cleanup()
    msms.cleanup()
  }
})

test('an inference refusal is decorated with the deployed profiles and never spawns', async () => {
  const ei = makeRuntime()
  const msms = makeRuntime()
  try {
    const refusal = Object.assign(
      new Error('INFERENCE_UNSUPPORTED: ESI/APCI with only MS1 scans\nEvidence:\n- ionization: electrospray ionization'),
      { code: 'INFERENCE_UNSUPPORTED' },
    )
    const stub = stubSearchBridge(msms, { prepareError: refusal })
    const tools = buildTools(stub.bridge, makeProfilesConfig(ei, msms), undefined, {
      spawn: () => { stub.markSpawned(); return { pid: 1 } },
    })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    await assert.rejects(
      () => search.execute({ source: 'x.mzML', profile: 'auto' }, { signal: undefined }),
      (error) => {
        assert.equal(error.code, 'INFERENCE_UNSUPPORTED')
        assert.match(error.message, /Evidence:/)
        assert.match(error.message, /Deployed profiles:/)
        assert.match(error.message, /ei-mainlib/)
        return true
      },
    )
    assert.equal(stub.spawned(), false)
  } finally {
    ei.cleanup()
    msms.cleanup()
  }
})

test('auto reports the missing profile, keeping the query as evidence', async () => {
  const ei = makeRuntime()
  try {
    const stub = stubSearchBridge(ei, {
      inference: { verdict: 'msms', spectrumType: 'msms', libraryFamily: 'hr' },
    })
    const tools = buildTools(stub.bridge, {
      defaultProfile: 'ei-mainlib',
      profiles: { 'ei-mainlib': profileOf(ei, 'ei-mainlib', 'ei', 'mainlib') },
    }, undefined, { spawn: () => ({}) })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    await assert.rejects(
      () => search.execute({ source: 'x.mzML', profile: 'auto' }, { signal: undefined }),
      (error) => {
        assert.equal(error.code, 'PROFILE_NOT_DEPLOYED')
        assert.match(error.message, /msms/)
        assert.match(error.message, /Build one with tools\/prepare-runtime\.ps1/)
        assert.match(error.message, /Query written/)
        assert.ok(error.extra.queryPath.endsWith('q.msp'))
        assert.equal(error.extra.inference.libraryFamily, 'hr')
        return true
      },
    )
  } finally {
    ei.cleanup()
  }
})

test('an unknown library family with two same-type profiles is ambiguous', async () => {
  const ei = makeRuntime()
  const hr = makeRuntime()
  const lr = makeRuntime()
  try {
    const stub = stubSearchBridge(hr, {
      inference: { verdict: 'msms', spectrumType: 'msms', libraryFamily: null },
    })
    const tools = buildTools(stub.bridge, {
      defaultProfile: 'ei-mainlib',
      profiles: {
        'ei-mainlib': profileOf(ei, 'ei-mainlib', 'ei', 'mainlib'),
        'msms-hr': profileOf(hr, 'msms-hr', 'msms', 'hr'),
        'msms-lr': profileOf(lr, 'msms-lr', 'msms', 'lr'),
      },
    }, undefined, { spawn: () => ({}) })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    await assert.rejects(
      () => search.execute({ source: 'x.mzML', profile: 'auto' }, { signal: undefined }),
      (error) => {
        assert.equal(error.code, 'PROFILE_AMBIGUOUS')
        return true
      },
    )
  } finally {
    ei.cleanup()
    hr.cleanup()
    lr.cleanup()
  }
})

test('auto and spectrumType are contradictory selectors', async () => {
  const ei = makeRuntime()
  try {
    const tools = buildTools(stubSearchBridge(ei).bridge, {
      defaultProfile: 'ei-mainlib',
      profiles: { 'ei-mainlib': profileOf(ei, 'ei-mainlib', 'ei', 'mainlib') },
    }, undefined, { spawn: () => ({}) })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    await assert.rejects(
      () => search.execute({ source: 'x.mzML', profile: 'auto', spectrumType: 'ei' }, { signal: undefined }),
      (error) => {
        assert.equal(error.code, 'PROFILE_CONFLICT')
        return true
      },
    )
  } finally {
    ei.cleanup()
  }
})

test('nist_check lists every profile and what auto can choose', async () => {
  const ei = makeRuntime()
  const msms = makeRuntime()
  try {
    const stub = stubSearchBridge(ei)
    const tools = buildTools(stub.bridge, makeProfilesConfig(ei, msms), undefined, { spawn: () => ({}) })
    const check = tools.find((tool) => tool.name === CHECK_TOOL_NAME)
    const value = await check.execute({ profile: 'msms-hr' }, { signal: undefined })
    assert.equal(value.profiles.length, 2)
    assert.deepEqual(value.auto.types.sort(), ['ei', 'msms'])
    assert.deepEqual(value.auto.families.sort(), ['hr', 'mainlib'])
    assert.match(value.auto.note, /auto can choose/)
    assert.equal(value.libraryRoot, null)
    // `null`, not `[]`: the stub preflight reports no library facts at all, which means
    // "could not find out" — "none installed" is a different answer and must not be
    // inferred from a missing key.
    assert.equal(value.installedLibraries, null)

    await assert.rejects(
      () => check.execute({ profile: 'auto' }, { signal: undefined }),
      (error) => {
        assert.equal(error.code, 'PROFILE_AUTO_NEEDS_SOURCE')
        assert.match(error.message, /dryRun/)
        return true
      },
    )
  } finally {
    ei.cleanup()
    msms.cleanup()
  }
})

test('nist_check forwards the declared library family to the preflight', async () => {
  const ei = makeRuntime()
  const msms = makeRuntime()
  try {
    const stub = stubSearchBridge(ei)
    const tools = buildTools(stub.bridge, makeProfilesConfig(ei, msms), undefined, { spawn: () => ({}) })
    const check = tools.find((tool) => tool.name === CHECK_TOOL_NAME)
    await check.execute({ profile: 'msms-hr' }, { signal: undefined })
    const entry = stub.calls.find(([name]) => name === 'preflight')
    // Without this value the preflight cannot compare the declaration with the libraries
    // the INI lists, and a Tandem profile built around the EI library passes every check.
    assert.equal(entry[1].libraryFamily, 'hr')
  } finally {
    ei.cleanup()
    msms.cleanup()
  }
})

test('a dry run reports a failing preflight instead of throwing', async () => {
  const runtime = makeRuntime()
  try {
    let spawned = false
    const stub = stubSearchBridge(runtime, {
      preflight: {
        ok: false,
        checks: [{
          name: 'libraries-family',
          status: 'fail',
          detail: 'the profile is Tandem but [Libraries] lists EI libraries: mainlib',
          fix: 'rebuild the profile around a Tandem library',
        }],
        profile: {},
      },
    })
    const tools = buildTools(stub.bridge, makeConfig(runtime), undefined, {
      spawn: () => { spawned = true; return { pid: 1 } },
    })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    const value = await search.execute({ source: 'x.csv', dryRun: true }, { signal: undefined })
    // The dry run exists to show what would be used; throwing away the checks is exactly
    // what the caller came for. The verdict travels in the payload instead.
    assert.equal(value.dryRun, true)
    assert.equal(value.ok, false)
    assert.equal(value.failures.length, 1)
    assert.match(value.failures[0].detail, /mainlib/)
    assert.equal(typeof value.queryPath, 'string')
    assert.equal(spawned, false)
    const rendered = search.output.render({}, value)[0].text
    assert.match(rendered, /NOT ready/)
    assert.match(rendered, /1 check\(s\) failed/)
  } finally {
    runtime.cleanup()
  }
})

test('a zero hit count is refused before the search slot is taken', async () => {
  const runtime = makeRuntime()
  try {
    const stub = stubSearchBridge(runtime)
    const tools = buildTools(stub.bridge, makeConfig(runtime), undefined, { spawn: () => ({}) })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    await assert.rejects(
      () => search.execute({ source: 'x.csv', topN: 0 }, { signal: undefined }),
      (error) => {
        assert.equal(error.code, 'BAD_ARG')
        assert.match(error.message, /topN/)
        return true
      },
    )
    assert.deepEqual(stub.calls, [], 'a bad count must not write a query or run a preflight')

    const check = tools.find((tool) => tool.name === CHECK_TOOL_NAME)
    await assert.rejects(
      () => check.execute({ topN: 0 }, { signal: undefined }),
      (error) => {
        assert.equal(error.code, 'BAD_ARG')
        return true
      },
    )
  } finally {
    runtime.cleanup()
  }
})

test('an explicit query name reaches the MSP build', async () => {
  const runtime = makeRuntime()
  try {
    const stub = stubSearchBridge(runtime)
    const tools = buildTools(stub.bridge, makeConfig(runtime), undefined, { spawn: () => ({}) })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    await search.execute(
      { source: 'x.csv', name: 'sample RT3.0319 MS2', dryRun: true },
      { signal: undefined },
    )
    const entry = stub.calls.find(([name]) => name === 'prepareQuery')
    assert.equal(entry[1].name, 'sample RT3.0319 MS2')
  } finally {
    runtime.cleanup()
  }
})

test('a call still naming the pre-rename msLevel is rejected rather than ignored', async () => {
  // 参数根是开放对象，未声明的键能穿过 `defineTool` 的校验；旧键若被静默丢弃，
  // 选区会退化成"没指定级数"。这里锁住"明确报错且不触达 worker"。
  const runtime = makeRuntime()
  try {
    const stub = stubSearchBridge(runtime)
    const tools = buildTools(stub.bridge, makeConfig(runtime), undefined, { spawn: () => ({}) })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    await assert.rejects(
      () => search.execute(
        { source: 'x.csv', retentionTimeMin: 3.0319, msLevel: 2, dryRun: true },
        { signal: undefined },
      ),
      /msLevel was renamed to readMsLevel/,
    )
    assert.equal(stub.calls.length, 0, 'a stale argument must not reach the worker')
  } finally {
    runtime.cleanup()
  }
})

test('auto without a settled family records why the profile was chosen', async () => {
  const runtime = makeRuntime()
  try {
    const stub = stubSearchBridge(runtime, {
      inference: {
        verdict: 'msms',
        spectrumType: 'msms',
        libraryFamily: null,
        confidence: 'supported',
      },
    })
    // One Tandem profile that declares no family: it is usable only because it is the
    // only one, and the snapshot has to say so instead of implying the evidence picked it.
    const config = {
      defaultProfile: 'msms-any',
      profiles: { 'msms-any': profileOf(runtime, 'msms-any', 'msms') },
      searchTimeoutS: 2,
      graceMs: 100,
    }
    const tools = buildTools(stub.bridge, config, undefined, { spawn: () => ({}) })
    const search = tools.find((tool) => tool.name === SEARCH_TOOL_NAME)
    const value = await search.execute(
      { source: 'x.csv', profile: 'auto', dryRun: true },
      { signal: undefined },
    )
    assert.equal(value.profile.name, 'msms-any')
    assert.match(value.warnings.join(' '), /did not settle a library family/)
  } finally {
    runtime.cleanup()
  }
})

test('nist_hits ids stay unique when two parses are dispatched in one millisecond', () => {
  // The id names the hit table and the report, and both are created exclusively; a
  // collision would turn two legitimate parses into one error and one lost report. The
  // parse tool does not sit under the search slot, so two calls in one message really can
  // share a millisecond — the counter, not the clock, has to make them differ.
  const now = 1_790_000_000_123
  const ids = [newParseRunId(now), newParseRunId(now), newParseRunId(now)]

  assert.equal(new Set(ids).size, 3, `ids must differ, got ${ids.join(', ')}`)
  for (const id of ids) assert.match(id, /^parse-[0-9a-z]+-\d{2,}$/)
})
