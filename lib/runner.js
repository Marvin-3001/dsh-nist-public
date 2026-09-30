/**
 * The NIST MS Search side of the plugin: the only code that touches the runtime
 * directory.
 *
 * Each rule below is a failure that presents as a silent hang if it is broken. The two
 * locator rules follow NIST's own interface note for third-party data systems and were
 * confirmed against a real installation:
 *
 * 1. The automation reads `AUTOIMP.MSD` from the **program directory** — the folder
 *    holding `nistms.exe`. NIST requires the first locator file to sit in the same
 *    folder as the program, which is why `workDir` must be that folder.
 * 2. The locator chain is **two levels**: `AUTOIMP.MSD` holds the path of a
 *    second-level file, and that file holds `<msp path> OVERWRITE`. Writing the MSP
 *    path straight into `AUTOIMP.MSD` imports nothing and writes no result file.
 * 3. The action word is **mandatory**: a bare path imports nothing.
 * 4. The automation implementation lives in `nistms.exe`, so that is the program this
 *    plugin starts. `nistms$.exe` is a 40 KB launcher whose job is the single-instance
 *    hand-off to an already-running instance; this plugin stages its own locator files
 *    and serialises its own searches, so it has no use for that hand-off.
 * 5. **The process exit code is not a completion signal.** `nistms.exe` is a GUI
 *    program that keeps running after the search, and a second launch hands off to
 *    the running instance and exits immediately. Completion is `SRCREADY.TXT`.
 *
 * The search runs confined to a *copy* of the program directory, so the real NIST
 * installation is never written to.
 *
 * @module dsh-nist/runner
 */

import { existsSync, readFileSync, rmSync, unlinkSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

/** Level-1 locator file name, fixed by NIST. */
export const AUTOIMP_NAME = 'AUTOIMP.MSD'

/** Completion signal written by NIST when the search finished. */
export const READY_NAME = 'SRCREADY.TXT'

/** The hit table NIST writes next to the ready signal. */
export const RESULT_NAME = 'SRCRESLT.TXT'

/** Action word in the second-level locator; without it nothing is imported. */
export const OVERWRITE = 'OVERWRITE'

/** Poll interval while waiting for the completion signal. */
const POLL_INTERVAL_MS = 400

/** A search that finished must produce a result file within this grace period. */
const RESULT_GRACE_MS = 3000

/**
 * A runner failure carrying a machine-readable code.
 */
export class NistRunnerError extends Error {
  /**
   * @param {string} code - machine-readable failure code.
   * @param {string} message - human-readable explanation.
   * @param {object} [extra] - structured context, e.g. the paths left for inspection.
   */
  constructor(code, message, extra = undefined) {
    super(message)
    this.name = 'NistRunnerError'
    this.code = code
    if (extra !== undefined) this.extra = extra
  }
}

/** @param {number} ms - milliseconds to wait. @returns {Promise<void>} */
function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

/**
 * Delete a file if it exists, ignoring a race where it vanished already.
 *
 * Only `ENOENT` is ignored. Any other failure means the file is still there — a foreign
 * process holding it open, an ACL denial — and that must not be swallowed, because a
 * leftover `SRCREADY.TXT`/`SRCRESLT.TXT` is then read as *this* run's completion signal
 * and result.
 *
 * @param {string} path - the file to remove.
 */
function removeIfPresent(path) {
  try {
    rmSync(path, { force: true })
  } catch (error) {
    if (error?.code !== 'ENOENT') throw error
  }
}

/**
 * Verify the runtime directory is writable, from this process.
 *
 * This is the authoritative probe: the Node layer owns the search-directory write.
 * A confined Python child cannot make it even when the plugin as a whole can, which
 * is why the Python preflight treats its own denial as inconclusive.
 *
 * @param {string} workDir - the runtime directory.
 * @returns {{writable: boolean, error?: string}} the probe result.
 */
export function probeWritable(workDir) {
  const probe = join(workDir, '.dsh-nist-write-probe')
  try {
    writeFileSync(probe, 'probe', { encoding: 'ascii' })
    // Best effort: the probe answers "can this directory be written", and the write above
    // already answered it. Failing to tidy up the probe file would otherwise be reported
    // as "not writable", which would refuse a perfectly good deployment.
    tryUnlink(probe)
    return { writable: true }
  } catch (error) {
    return {
      writable: false,
      error: error instanceof Error ? `${error.name}: ${error.message}` : String(error),
    }
  }
}

/**
 * Write the two-level locator chain.
 *
 * Exported because the tests assert the exact bytes: the chain is the contract with
 * NIST, and both failure modes (missing second level, missing action word) are
 * silent.
 *
 * @param {object} spec - where the chain goes and what it points at.
 * @param {string} spec.workDir - the program directory (the automation root).
 * @param {string} spec.queryPath - the MSP file to import.
 * @param {string} spec.specPath - where to write the second-level locator.
 * @returns {{autoimpPath: string, specPath: string, specLine: string}} what was written.
 */
export function stageLocator({ workDir, queryPath, specPath }) {
  const specLine = `${queryPath} ${OVERWRITE}`
  writeFileSync(specPath, `${specLine}\r\n`, { encoding: 'ascii', flag: 'w' })
  const autoimpPath = join(workDir, AUTOIMP_NAME)
  writeFileSync(autoimpPath, `${specPath}\r\n`, { encoding: 'ascii', flag: 'w' })
  return { autoimpPath, specPath, specLine }
}

/**
 * Read the locator chain back, so a caller can assert what NIST will see.
 * @param {string} workDir - the program directory.
 * @returns {{autoimp: string, specPath: string, spec: string}} the chain contents.
 */
export function readLocator(workDir) {
  const autoimpPath = join(workDir, AUTOIMP_NAME)
  const autoimp = existsSync(autoimpPath) ? readFileSync(autoimpPath, 'latin1').trim() : ''
  const spec = autoimp && existsSync(autoimp) ? readFileSync(autoimp, 'latin1').trim() : ''
  return { autoimp, specPath: autoimp, spec }
}

/**
 * Run one search and return where the result landed.
 *
 * The caller is responsible for holding the search slot; this function only does
 * the sequence and cleans up the stale markers it depends on.
 *
 * @param {object} options - how to run and how long to wait.
 * @param {string} options.programPath - the `nistms.exe` of the runtime copy.
 * @param {string} options.workDir - the runtime copy directory (the automation root).
 * @param {string} options.queryPath - the MSP file produced by `prepareQuery`.
 * @param {string} options.specPath - where the second-level locator is written.
 * @param {(spec: object) => object} options.spawn - spawns a process (the subprocess seam).
 * @param {number} options.searchTimeoutS - how long to wait for the completion signal.
 * @param {number} [options.graceMs] - termination grace for the process tree.
 * @param {(message: string) => void} [options.onDiagnostic] - operator log sink.
 * @param {(ms: number) => Promise<void>} [options.wait] - sleep function, injectable for tests.
 * @param {AbortSignal} [options.signal] - caller-owned cancellation. Checked before the
 *   process is launched and once per poll interval afterwards; a cancelled search throws
 *   `ABORTED` and still terminates the process tree through the `finally` below.
 * @returns {Promise<{resultPath: string, readyPath: string, elapsedMs: number, specLine: string}>}
 */
export async function runSearch({
  programPath,
  workDir,
  queryPath,
  specPath,
  spawn,
  searchTimeoutS,
  graceMs = 5000,
  onDiagnostic,
  wait = sleep,
  signal,
}) {
  if (!existsSync(programPath)) {
    throw new NistRunnerError('PROGRAM_MISSING', `'${programPath}' does not exist`)
  }
  if (!existsSync(queryPath)) {
    throw new NistRunnerError('QUERY_MISSING', `'${queryPath}' does not exist`)
  }

  // Checked before anything is touched: a search cancelled before it starts must not
  // clear markers, stage a locator, or launch a process.
  if (signal?.aborted === true) {
    throw new NistRunnerError(
      'ABORTED',
      'the search was cancelled before it started, so no NIST instance was launched',
      { workDir, queryPath },
    )
  }

  const readyPath = join(workDir, READY_NAME)
  const resultPath = join(workDir, RESULT_NAME)

  // Clear the previous run's evidence first: a stale SRCREADY.TXT would make this run
  // look complete the moment it starts, and a stale SRCRESLT.TXT would then be parsed as
  // this run's hits. Both must be gone, and "we tried to delete it" is not "it is gone":
  // a file another process holds open, or a path that cannot be removed, used to be
  // swallowed here and the run then reported the *previous* search's result as its own.
  try {
    removeIfPresent(readyPath)
    removeIfPresent(resultPath)
  } catch (error) {
    throw new NistRunnerError(
      'STALE_MARKER',
      `could not clear a marker left by an earlier run: ${error?.message ?? String(error)}. `
      + `A stale ${READY_NAME} would make this run look finished immediately, and a stale `
      + `${RESULT_NAME} would be read as this run's result. Close whatever holds the file `
      + `(a leftover NIST instance, another tool) or remove it from '${workDir}' and retry.`,
      { workDir, queryPath },
    )
  }
  if (existsSync(readyPath) || existsSync(resultPath)) {
    // Deleting can fail without throwing (the path may not be what we think it is), so
    // the only trustworthy statement is the directory listing itself.
    const still = [readyPath, resultPath].filter((path) => existsSync(path))
    throw new NistRunnerError(
      'STALE_MARKER',
      `'${still.join("', '")}' is still present after clearing. A stale marker would make `
      + `this run report an earlier search's result, so the search was not started.`,
      { workDir, queryPath },
    )
  }

  const staged = stageLocator({ workDir, queryPath, specPath })
  onDiagnostic?.(`NIST locator staged: ${staged.autoimpPath} -> ${staged.specLine}`)

  const started = Date.now()
  const child = spawn({
    argv: [programPath, '/INSTRUMENT', '/PAR=2'],
    cwd: workDir,
    graceMs,
  })
  if (child?.pid === -1) {
    throw new NistRunnerError('SPAWN_FAILED', `spawning '${programPath}' failed`)
  }

  // Every exit from here — timeout, missing result file, or success — must stop the
  // process tree. `nistms.exe` keeps running after a search, and a surviving
  // instance absorbs the next launch and exits immediately, after which this
  // plugin's own preflight refuses every further search. Leaving one behind is
  // therefore not a leak that merely wastes memory: it wedges the plugin.
  try {
    const deadline = started + searchTimeoutS * 1000
    let ready = false
    while (Date.now() < deadline) {
      await wait(POLL_INTERVAL_MS)
      // Cancellation is observed once per poll interval (400 ms). The process tree is
      // stopped by the `finally` below, so throwing here is enough — and the caller stops
      // holding the search slot instead of waiting out the whole timeout.
      if (signal?.aborted === true) {
        throw new NistRunnerError(
          'ABORTED',
          'the search was cancelled; the NIST instance started for it has been stopped',
          { workDir, queryPath, specLine: staged.specLine, elapsedMs: Date.now() - started },
        )
      }
      if (existsSync(readyPath)) {
        ready = true
        break
      }
    }

    const elapsedMs = Date.now() - started
    if (!ready) {
      // Leave the scene intact: the locator and any partial result are how a human
      // tells "still running" from "stuck on a hidden dialog". The process tree, by
      // contrast, is stopped by the `finally` below.
      throw new NistRunnerError(
        'SEARCH_TIMEOUT',
        `NIST wrote no ${READY_NAME} within ${searchTimeoutS}s. The runtime copy was left `
        + `as-is for inspection ('${workDir}'). A running NIST instance absorbs a new launch, `
        + 'and an import with nothing to search never signals completion. '
        + 'The instance started for this search has been stopped.',
        { workDir, queryPath, specLine: staged.specLine, elapsedMs },
      )
    }

    // The ready signal can land marginally before the result file is flushed.
    const resultDeadline = Date.now() + RESULT_GRACE_MS
    while (!existsSync(resultPath) && Date.now() < resultDeadline) {
      await wait(100)
      if (signal?.aborted === true) {
        throw new NistRunnerError(
          'ABORTED',
          'the search was cancelled while waiting for the result file; the NIST instance '
          + 'started for it has been stopped',
          { workDir, queryPath, specLine: staged.specLine, elapsedMs },
        )
      }
    }
    if (!existsSync(resultPath)) {
      throw new NistRunnerError(
        'NO_RESULT_FILE',
        `NIST signalled completion but wrote no ${RESULT_NAME}; check that the runtime profile has `
        + `'Automatic Search On' enabled (the spectrum would be imported and never searched). `
        + 'The instance started for this search has been stopped.',
        { workDir, queryPath, specLine: staged.specLine, elapsedMs },
      )
    }

    return { resultPath, readyPath, elapsedMs, specLine: staged.specLine }
  } finally {
    await terminate(child)
  }
}

/**
 * Terminate a spawned search process and wait for the tree to actually exit.
 *
 * `terminate()` only starts the provider's procedure; `waitForExit()` is what
 * proves the tree is quiescent. Waiting matters here because the next search is
 * refused while any `nistms.exe` is still alive, so returning before the exit is
 * observed would hand the next run a live instance to fight.
 *
 * @param {object|undefined} child - the process handle.
 * @returns {Promise<void>} resolves once termination was attempted.
 */
async function terminate(child) {
  if (!child) return
  try {
    child.terminate()
    await child.waitForExit()
  } catch {
    // Best effort: the next launch clears a stuck instance too.
  }
}

/**
 * Ask the OS which NIST processes are running.
 *
 * A live instance makes a new launch exit immediately, so this is checked before
 * searching rather than discovered as a timeout.
 *
 * @param {(spec: object) => Promise<{exitCode: number|null, stdout?: string}>} [runCaptured]
 *   - an injectable command runner; when omitted, `tasklist` is used on Windows.
 * @returns {Promise<boolean>} true when an instance appears to be running.
 */
export async function isNistRunning(runCaptured) {
  if (runCaptured === undefined) return false
  const outcome = await runCaptured({
    argv: ['tasklist', '/FI', 'IMAGENAME eq nistms.exe', '/NH'],
    capture: true,
  })
  const text = String(outcome?.stdout ?? '')
  return text.toLowerCase().includes('nistms.exe')
}

/**
 * Remove the plugin's own transient files from the runtime directory.
 *
 * Keeps the directory usable for a human: the locator would otherwise point at a
 * query from a finished run.
 *
 * @param {string} workDir - the runtime directory.
 * @param {string} [specPath] - the second-level locator to remove as well.
 */
export function cleanTransient(workDir, specPath) {
  // Best effort on purpose: this runs in a `finally`, so throwing here would replace the
  // real error with a cleanup error. A marker that survives is not silently forgiven —
  // the next `runSearch` verifies the directory is clean before it starts and refuses
  // with STALE_MARKER if it is not.
  tryUnlink(join(workDir, AUTOIMP_NAME))
  tryUnlink(join(workDir, READY_NAME))
  if (specPath) tryUnlink(specPath)
}

/**
 * Delete a file, ignoring absence and any failure. For callers where a leftover file is
 * cosmetic rather than a correctness problem; use `removeIfPresent` when the file's
 * absence is something the caller depends on.
 * @param {string} path - the file to remove.
 */
export function tryUnlink(path) {
  try {
    unlinkSync(path)
  } catch {
    // Nothing to do.
  }
}
