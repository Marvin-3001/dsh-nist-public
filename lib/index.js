/**
 * NIST MS Search library matching for the DeepSeek Harness.
 *
 * The plugin turns a readable mass spectrum (an mzML file, or a peak CSV with
 * `mz,intensity` columns) into an MSP query, drives the official NIST automation
 * to search the installed libraries, and produces a hit table plus a readable
 * report. It never uses a third-party parser on the NIST binary libraries, and it
 * never writes into the NIST installation: searches run in a dedicated runtime
 * copy of the program directory, whose location is `workDir`.
 *
 * Every deployment-varying value — the interpreter, the runtime copy, the library
 * directories, the profile's spectrum type, the hit count, the search deadline —
 * arrives through plugin config, so the bundle patch is the single place a
 * deployment changes them.
 *
 * @module dsh-nist
 */

import { existsSync, statSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { NistBridge, defaultPythonPath } from './bridge.js'
import { buildTools } from './tools.js'

export const name = 'dsh-nist'
export const inject = ['tools', 'subprocess']

/**
 * Default bound on one worker request.
 *
 * It does **not** cover the NIST search itself: the wait for `SRCREADY.TXT` happens in
 * this Node layer and is bounded by `searchTimeoutS`. A worker request is "write the
 * query" or "parse the result and render the report", so this only has to be generous
 * enough for a large peak list and a large hit table.
 */
const DEFAULT_REQUEST_TIMEOUT_MS = 900_000

/** Default grace period for terminating a worker's process tree. */
const DEFAULT_GRACE_MS = 5000

/** Default bound on the wait for NIST's completion signal. */
const DEFAULT_SEARCH_TIMEOUT_S = 300

/** Spectrum types the plugin understands, and the profile each needs. */
const SPECTRUM_TYPES = ['ei', 'msms']

/**
 * Compare two directories the way this platform does.
 *
 * `resolve` normalises separators and `..` but not case, and Windows paths are
 * case-insensitive, so a lower-case comparison is what makes `D:\NIST` and `d:\nist` the
 * same directory there. Symlinks are deliberately not followed: the runtime copy is an
 * ordinary directory, and realpath would fail on a path that does not exist yet.
 *
 * @param {string} a - the first directory.
 * @param {string} b - the second directory.
 * @returns {boolean} true when both name the same directory.
 */
function sameDirectory(a, b) {
  const left = resolve(a)
  const right = resolve(b)
  return process.platform === 'win32' ? left.toLowerCase() === right.toLowerCase() : left === right
}

/**
 * Refuse to compose when the deployment layout cannot work.
 *
 * Failing here rather than at the first call is deliberate: a missing runtime copy
 * or a library directory that is not a NIST library would otherwise surface as
 * "the search returned no hits", which is exactly the diagnostic dead end the POC
 * spent the longest on.
 *
 * @param {object} config - the deployment configuration.
 * @returns {object} the normalized configuration.
 */
function resolveConfig(config) {
  const programPath = typeof config.programPath === 'string' && config.programPath.trim() !== ''
    ? config.programPath.trim()
    : undefined
  if (programPath === undefined) {
    throw new Error(
      'dsh-nist: programPath is required. Point it at nistms.exe inside a runtime copy of the '
      + 'NIST program directory (see README), not at the installation itself.',
    )
  }
  if (!existsSync(programPath)) {
    throw new Error(
      `dsh-nist: programPath '${programPath}' does not exist. Build the runtime copy first: copy `
      + 'every top-level file of the NIST program directory except the library subdirectories.',
    )
  }
  if (programPath.toLowerCase().endsWith('nistms$.exe')) {
    throw new Error(
      'dsh-nist: programPath points at nistms$.exe, a launcher for the single-instance '
      + 'hand-off to an already-running instance. Use nistms.exe, which carries the '
      + 'automation implementation this plugin drives.',
    )
  }

  const workDir = typeof config.workDir === 'string' && config.workDir.trim() !== ''
    ? config.workDir.trim()
    : dirname(programPath)
  if (!existsSync(workDir) || !statSync(workDir).isDirectory()) {
    throw new Error(`dsh-nist: workDir '${workDir}' is not a directory.`)
  }

  // The automation reads its locator file from the **program directory** (measured, see
  // runner.js rule 1), and the process is started with `cwd: workDir`. A workDir pointing
  // anywhere else therefore writes the locator where nothing reads it and the search waits
  // out its whole timeout — and if it pointed at the real installation, the plugin would
  // write into a directory it must treat as read-only. Both are silent, so this is a
  // composition-time failure rather than a warning.
  const programDir = dirname(programPath)
  if (!sameDirectory(workDir, programDir)) {
    throw new Error(
      `dsh-nist: workDir '${workDir}' is not the directory programPath lives in `
      + `('${programDir}'). The automation reads its locator from the program directory, so workDir `
      + 'must be that same directory — normally the runtime copy itself. Note that this is NOT the '
      + 'directory the NIST manual names for WorkDir32: point workDir at the runtime copy.',
    )
  }

  const iniPath = typeof config.iniPath === 'string' && config.iniPath.trim() !== ''
    ? config.iniPath.trim()
    : undefined
  // The profile that gets validated must be the one the automation reads. An iniPath
  // elsewhere validates a different file and then reports its profile as the runtime's.
  if (iniPath !== undefined && !sameDirectory(dirname(iniPath), workDir)) {
    throw new Error(
      `dsh-nist: iniPath '${iniPath}' is not inside workDir '${workDir}'. The runtime copy's own `
      + `nistms.ini is what the automation reads; point iniPath at '${join(workDir, 'nistms.ini')}' `
      + 'or omit the key to use that default.',
    )
  }

  const libraryDirs = Array.isArray(config.libraryDirs)
    ? config.libraryDirs.filter((entry) => typeof entry === 'string' && entry.trim() !== '')
    : []
  if (libraryDirs.length === 0) {
    throw new Error(
      'dsh-nist: libraryDirs is required. List the NIST library directories to verify (they are '
      + 'read-only to this plugin) — normally the MAIN and REPLICATE library directories of the '
      + 'installation, each of which contains LIBSIGN.MSD.',
    )
  }

  const spectrumType = typeof config.spectrumType === 'string' && config.spectrumType.trim() !== ''
    ? config.spectrumType.trim()
    : 'ei'
  if (!SPECTRUM_TYPES.includes(spectrumType)) {
    throw new Error(
      `dsh-nist: spectrumType must be one of ${SPECTRUM_TYPES.join(', ')}, got '${spectrumType}'.`,
    )
  }

  const topN = Number.isInteger(config.topN) && config.topN > 0 ? config.topN : 10
  const searchTimeoutS = Number.isFinite(config.searchTimeoutS) && config.searchTimeoutS > 0
    ? config.searchTimeoutS
    : DEFAULT_SEARCH_TIMEOUT_S

  return {
    programPath,
    workDir,
    iniPath,
    libraryDirs,
    spectrumType,
    topN,
    searchTimeoutS,
    winIniPath: typeof config.winIniPath === 'string' && config.winIniPath.trim() !== ''
      ? config.winIniPath.trim()
      : (process.platform === 'win32' ? join(process.env.windir ?? 'C:\\Windows', 'WIN.INI') : undefined),
    outputDir: typeof config.outputDir === 'string' && config.outputDir.trim() !== ''
      ? config.outputDir.trim()
      : undefined,
    graceMs: Number.isFinite(config.graceMs) ? config.graceMs : DEFAULT_GRACE_MS,
    requestTimeoutMs: Number.isFinite(config.requestTimeoutMs)
      ? config.requestTimeoutMs
      : DEFAULT_REQUEST_TIMEOUT_MS,
    autoTuneIni: config.autoTuneIni === true,
  }
}

/**
 * Build the worker handle and register the NIST tools.
 * @param {object} ctx - registrant context carrying the tool registry and the process seam.
 * @param {object} [config] - this deployment's paths, profile, and deadlines.
 */
export function apply(ctx, config = {}) {
  const logger = typeof ctx.logger === 'function' ? ctx.logger('dsh-nist') : undefined
  const onDiagnostic = (message) => { logger?.info(message) }

  const resolved = resolveConfig(config)

  const configuredPath = typeof config.pythonPath === 'string' && config.pythonPath.trim() !== ''
    ? config.pythonPath
    : undefined
  if (configuredPath !== undefined && !existsSync(configuredPath)) {
    // Fail at composition rather than at the first call: a wrong interpreter path
    // would otherwise look like "the NIST worker failed to start".
    throw new Error(
      `dsh-nist: pythonPath '${configuredPath}' does not exist. Point it at the interpreter that has `
      + 'pymzML installed, which is normally <plugin>/.venv/Scripts/python.exe.',
    )
  }
  const pythonPath = configuredPath ?? defaultPythonPath()
  if (configuredPath === undefined && !existsSync(pythonPath)) {
    onDiagnostic(
      `dsh-nist: no dedicated venv found, so '${pythonPath}' from PATH will be used; it must have `
      + 'pymzML installed or every mzML read will fail (peak CSV input keeps working).',
    )
  }

  const spawn = (spec) => ctx.subprocess.spawn({
    argv: spec.argv,
    cwd: spec.cwd,
    graceMs: spec.graceMs,
    stdio: { stdin: 'pipe', stdout: 'pipe', stderr: 'pipe' },
  })

  const bridge = new NistBridge({
    pythonDir: join(dirname(fileURLToPath(import.meta.url)), '..', 'python'),
    graceMs: resolved.graceMs,
    requestTimeoutMs: resolved.requestTimeoutMs,
    pythonPath,
    spawn,
    onDiagnostic,
  })

  const tools = buildTools(bridge, resolved, resolved.outputDir, { spawn, onDiagnostic })
  for (const tool of tools) {
    ctx.tools.register(tool)
  }
  onDiagnostic(
    `dsh-nist: registered ${tools.length} tools using interpreter '${pythonPath}', `
    + `runtime '${resolved.workDir}', spectrumType '${resolved.spectrumType}'`,
  )
  if (resolved.autoTuneIni) {
    onDiagnostic(
      'dsh-nist: autoTuneIni is declared but not implemented in this version; the NIST profile is '
      + 'never modified. The setting is ignored.',
    )
  }
  ctx.effect(() => () => bridge.dispose())
}
