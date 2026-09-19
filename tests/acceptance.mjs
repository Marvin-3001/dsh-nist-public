/**
 * Acceptance run: drive the plugin exactly as the harness would, against a real
 * NIST installation.
 *
 * `apply()` registers the tools with a stub context; the registered `nist_search`
 * tool is then executed with a real subprocess seam. Nothing is stubbed except the
 * harness itself, so this exercises the real composition, preflight, locator,
 * process, and report code paths end to end.
 *
 * This is an operator-run check, not part of the test suite: it needs a real NIST
 * installation and writes into the runtime copy. Configure it with environment
 * variables so it stays portable:
 *
 *   DSH_NIST_RUNTIME   runtime copy holding nistms.exe (required)
 *   DSH_NIST_LIBS      library directories to verify, path-separator separated
 *                      (default: <runtime>/../NIST/mainlib and .../replib if present)
 *   DSH_NIST_SAMPLE    peak CSV or mzML to search (required)
 *   DSH_NIST_RT        retention time in minutes, for mzML input
 *   DSH_NIST_TYPE      'ei' (default) or 'msms'
 *   DSH_NIST_INSTALL   the untouched installation directory, checked for
 *                      contamination at the end (default: the runtime's parent)
 *
 * Run with: DSH_NIST_RUNTIME=... DSH_NIST_SAMPLE=... node tests/acceptance.mjs
 */

import { spawn } from 'node:child_process'
import { existsSync, mkdirSync, readFileSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { apply } from '../lib/index.js'
import { SEARCH_TOOL_NAME, CHECK_TOOL_NAME } from '../lib/tools.js'

const PLUGIN = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const WORKSPACE = resolve(PLUGIN, '..')
const OUTPUT_DIR = join(PLUGIN, 'scratch', 'acceptance')

const RUNTIME = process.env.DSH_NIST_RUNTIME
if (!RUNTIME) {
  console.error('DSH_NIST_RUNTIME is required (the runtime copy holding nistms.exe).')
  process.exit(2)
}
const SAMPLE = process.env.DSH_NIST_SAMPLE
if (!SAMPLE) {
  console.error('DSH_NIST_SAMPLE is required (a peak CSV or mzML file to search).')
  process.exit(2)
}
const INSTALL = process.env.DSH_NIST_INSTALL ?? resolve(RUNTIME, '..')
const LIBRARY_DIRS = process.env.DSH_NIST_LIBS
  ? process.env.DSH_NIST_LIBS.split(process.platform === 'win32' ? ';' : ':').filter(Boolean)
  : [join(INSTALL, 'mainlib'), join(INSTALL, 'replib')].filter((path) => existsSync(path))

/** Wrap node:child_process.spawn in the shape the plugin's subprocess seam uses. */
function seamSpawn(spec) {
  const child = spawn(spec.argv[0], spec.argv.slice(1), {
    cwd: spec.cwd,
    stdio: ['pipe', 'pipe', 'pipe'],
    windowsHide: true,
  })
  let settled = false
  const done = new Promise((resolve, reject) => {
    child.on('error', (error) => { settled = true; reject(error) })
    child.on('close', (code) => { settled = true; resolve({ exitCode: code }) })
  })
  return {
    pid: child.pid ?? -1,
    stdin: child.stdin,
    stdout: child.stdout,
    stderr: child.stderr,
    done,
    terminate: () => { if (!settled) { try { child.kill() } catch { /* best effort */ } } },
    waitForExit: async () => { try { await done } catch { /* ignore */ } },
  }
}

const registered = []
const diagnostics = []
const ctx = {
  logger: () => ({ info: (message) => diagnostics.push(message) }),
  tools: { register: (tool) => registered.push(tool) },
  subprocess: { spawn: seamSpawn },
  effect: (fn) => { fn() },
}

const config = {
  programPath: join(RUNTIME, 'nistms.exe'),
  workDir: RUNTIME,
  libraryDirs: LIBRARY_DIRS,
  spectrumType: process.env.DSH_NIST_TYPE ?? 'ei',
  topN: 10,
  searchTimeoutS: 120,
}

mkdirSync(OUTPUT_DIR, { recursive: true })

console.log('=== apply() ===')
apply(ctx, config)
console.log('registered:', registered.map((tool) => tool.name).join(', '))
for (const line of diagnostics) console.log('  diag:', line)

const exec = { signal: undefined, agent: { session: { header: { cwd: WORKSPACE } } } }
const byName = (name) => registered.find((tool) => tool.name === name)

const spectrumType = process.env.DSH_NIST_TYPE ?? 'ei'
const retentionTimeMin = process.env.DSH_NIST_RT ? Number(process.env.DSH_NIST_RT) : undefined

console.log('\n=== nist_check ===')
const checkValue = await byName(CHECK_TOOL_NAME).execute({ spectrumType, topN: 10 }, exec)
console.log(byName(CHECK_TOOL_NAME).output.render({}, checkValue)[0].text.split('\n')[0])
for (const item of checkValue.checks) {
  console.log(`  [${item.status}] ${item.name}: ${item.detail}`)
}
if (!checkValue.ok) {
  console.error('\npreflight failed; aborting')
  process.exit(2)
}

console.log('\n=== nist_search (real spectrum -> real NIST search) ===')
const started = Date.now()
const value = await byName(SEARCH_TOOL_NAME).execute({
  source: SAMPLE,
  spectrumType,
  ...retentionTimeMin === undefined ? {} : { retentionTimeMin },
  minRelativePercent: 1.0,
  outputDir: OUTPUT_DIR,
  topN: 10,
}, exec)
console.log(byName(SEARCH_TOOL_NAME).output.render({}, value)[0].text.split('\n')[0])
console.log(`elapsed: ${((Date.now() - started) / 1000).toFixed(1)}s`)

const { summary, paths } = value
console.log('\nhits:', summary.hitCount, '| noHits:', summary.noHits, '| recognized:', summary.recognized)
for (const hit of summary.topHits.slice(0, 3)) {
  console.log(`  #${hit.rank} ${hit.name} (MF ${hit.match}, RMF ${hit.reverseMatch}, CAS ${hit.cas}, ${hit.library})`)
}

console.log('\nartifacts:')
for (const [key, target] of Object.entries(paths)) {
  console.log(`  ${key}: ${target} ${existsSync(target) ? `(${readFileSync(target).length} bytes)` : '(MISSING)'}`)
}

console.log('\n=== report head ===')
console.log(readFileSync(paths.report, 'utf8').split('\n').slice(0, 24).join('\n'))

console.log('\n=== runtime directory left clean? ===')
for (const name of ['AUTOIMP.MSD', 'SRCREADY.TXT', 'SRCRESLT.TXT', 'dsh-nist.filespec.fil']) {
  console.log(`  ${name}: ${existsSync(join(RUNTIME, name)) ? 'PRESENT (leak)' : 'absent'}`)
}

console.log('\n=== archived raw NIST output ===')
const archived = paths.resultCopy
if (archived && existsSync(archived)) {
  const raw = readFileSync(archived, 'latin1')
  console.log(`  ${archived} (${raw.length} bytes)`)
  console.log(`  first hit line: ${raw.split(/\r?\n/).find((line) => line.startsWith('Hit 1')) ?? '(none)'}`.slice(0, 160))
} else {
  console.log('  MISSING — the raw result was not archived')
}

console.log('\n=== real NIST installation untouched? ===')
for (const name of ['AUTOIMP.MSD', 'SRCREADY.TXT', 'SRCRESLT.TXT']) {
  console.log(`  ${join(INSTALL, name)}: ${existsSync(join(INSTALL, name)) ? 'PRESENT (contamination)' : 'absent'}`)
}

process.exit(summary.hitCount > 0 ? 0 : 1)
