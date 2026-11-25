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
 * Deployment-varying values arrive through plugin config: the interpreter, one or
 * more NIST profiles, the library directories, the profile's spectrum type, the hit
 * count, and the deadlines.
 *
 * @module dsh-nist
 */

import { existsSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { NistBridge, defaultPythonPath } from './bridge.js'
import { resolveConfig } from './config.js'
import { registerSkill } from './skill.js'
import { buildTools } from './tools.js'

export const name = 'dsh-nist'
export const inject = ['tools', 'subprocess']

export { AUTO_PROFILE, KNOWN_LIBRARY_FAMILIES } from './config.js'

/** Default bound on one worker request; the search wait is bounded separately. */
const DEFAULT_REQUEST_TIMEOUT_MS = 900_000

/** Default grace period for terminating a worker's process tree. */
const DEFAULT_GRACE_MS = 5000

/** @param {unknown} value @returns {string|undefined} a trimmed non-empty string. */
function trimmed(value) {
  return typeof value === 'string' && value.trim() !== '' ? value.trim() : undefined
}

/**
 * Build the worker handle and register the NIST tools.
 * @param {object} ctx - registrant context carrying the tool registry and the process seam.
 * @param {object} [config] - this deployment's profiles, paths, and deadlines.
 */
export function apply(ctx, config = {}) {
  const logger = typeof ctx.logger === 'function' ? ctx.logger('dsh-nist') : undefined
  const onDiagnostic = (message) => { logger?.info(message) }

  const resolved = resolveConfig(config)
  for (const warning of resolved.warnings) onDiagnostic(`dsh-nist: ${warning}`)

  const configuredPath = trimmed(config.pythonPath)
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
    graceMs: resolved.graceMs ?? DEFAULT_GRACE_MS,
    requestTimeoutMs: resolved.requestTimeoutMs ?? DEFAULT_REQUEST_TIMEOUT_MS,
    pythonPath,
    spawn,
    onDiagnostic,
  })

  const tools = buildTools(bridge, resolved, resolved.outputDir, { spawn, onDiagnostic })
  for (const tool of tools) {
    ctx.tools.register(tool)
  }
  const profileNames = Object.keys(resolved.profiles)
  onDiagnostic(
    `dsh-nist: registered ${tools.length} tools using interpreter '${pythonPath}', `
    + `${profileNames.length} profile(s) (${profileNames.join(', ')}), default '${resolved.defaultProfile}'`,
  )
  if (resolved.autoTuneIni) {
    onDiagnostic(
      'dsh-nist: autoTuneIni is declared but not implemented in this version; the NIST profile is '
      + 'never modified. The setting is ignored.',
    )
  }
  registerSkill(ctx)
  ctx.effect(() => () => bridge.dispose())
}
