/**
 * Owns the resident Python worker and the single search slot.
 *
 * Two independent serialization requirements meet here:
 *
 * 1. The worker speaks line-delimited JSON over stdin, so requests must not
 *    interleave: one request is answered before the next line is read.
 * 2. NIST MS Search has exactly one working directory, with fixed file names
 *    (`AUTOIMP.MSD`, `SRCREADY.TXT`, `SRCRESLT.TXT`). Two concurrent searches
 *    would overwrite each other's locator and read each other's results. So the
 *    whole prepare → search → finalize sequence runs under one lock, not just the
 *    individual worker calls.
 *
 * @module dsh-nist/bridge
 */

import { existsSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

/** A worker line larger than this means the worker is not speaking the protocol. */
const MAX_LINE_BYTES = 4 << 20

/** Retained stderr lines used to explain an unexpected worker exit. */
const STDERR_TAIL_LINES = 20

/** Shared no-op, used to settle the serialization queue. */
function noop() {}

/** A worker failure carrying a machine-readable code the caller may branch on. */
export class NistWorkerError extends Error {
  /**
   * @param {string} code - machine-readable failure code.
   * @param {string} message - human-readable explanation, safe to surface to the model.
   * @param {object} [extra] - optional structured context (for example a preflight report).
   */
  constructor(code, message, extra = undefined) {
    super(message)
    this.name = 'NistWorkerError'
    this.code = code
    if (extra !== undefined) this.extra = extra
  }
}

/**
 * Split a byte stream into complete lines.
 * @param {import('node:stream').Readable} stream - the readable to consume.
 * @param {(line: string) => void} onLine - called once per non-empty line.
 * @param {() => void} onOversized - called when a line exceeds the cap.
 */
function readLines(stream, onLine, onOversized) {
  let buffer = ''
  stream.setEncoding('utf8')
  stream.on('data', (chunk) => {
    buffer += chunk
    for (;;) {
      const index = buffer.indexOf('\n')
      if (index < 0) break
      const line = buffer.slice(0, index).trim()
      buffer = buffer.slice(index + 1)
      if (line.length > 0) onLine(line)
    }
    if (buffer.length > MAX_LINE_BYTES) {
      buffer = ''
      onOversized()
    }
  })
}

/**
 * Default interpreter: the dedicated venv that ships inside this package.
 *
 * The plugin keeps pymzML out of whatever `python` happens to be on PATH, so the
 * deployment does not have to install anything into its own interpreter.
 * @returns {string} the interpreter path this package would use by default.
 */
export function defaultPythonPath() {
  const pluginRoot = join(dirname(fileURLToPath(import.meta.url)), '..')
  const venv = join(pluginRoot, '.venv')
  const candidates = process.platform === 'win32'
    ? [join(venv, 'Scripts', 'python.exe')]
    : [join(venv, 'bin', 'python3'), join(venv, 'bin', 'python')]
  for (const candidate of candidates) {
    if (existsSync(candidate)) return candidate
  }
  // Fall back to PATH so a deployment that installed pymzML itself still works.
  return process.platform === 'win32' ? 'python' : 'python3'
}

/**
 * The plugin's handle on the Python worker plus the search lock.
 *
 * One instance owns at most one live process. A crashed or overdue worker is
 * killed and replaced by the next request.
 */
export class NistBridge {
  /** @type {object} */
  #options
  /** @type {object|undefined} */
  #worker
  /** @type {Promise<void>|undefined} */
  #starting
  /** @type {Map<number, object>} */
  #pending = new Map()
  #nextId = 1
  /** @type {string[]} */
  #stderr = []
  /** @type {Promise<unknown>} */
  #queue = Promise.resolve()
  /** @type {Promise<unknown>} */
  #searchQueue = Promise.resolve()
  #disposed = false
  /** @type {boolean} */
  #busy = false

  /**
   * @param {object} options - interpreter, paths, deadlines, spawner, diagnostics.
   * @param {string} options.pythonDir - directory holding the `nist_bridge` package.
   * @param {number} options.graceMs - termination grace for the process tree.
   * @param {number} options.requestTimeoutMs - bound on one worker request.
   * @param {(spec: object) => object} options.spawn - spawns the worker process.
   * @param {string} [options.pythonPath] - interpreter to run.
   * @param {Record<string, unknown>} [options.defaults] - deployment defaults merged under every
   *   request's arguments, so config can pin paths without the model repeating them.
   * @param {(message: string) => void} [options.onDiagnostic] - operator log sink.
   */
  constructor(options) {
    this.#options = options
  }

  /** @returns {string} the interpreter this bridge will run. */
  get pythonPath() {
    return this.#options.pythonPath ?? defaultPythonPath()
  }

  /**
   * Handshake payload: proves the worker is alive and reports its abilities.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   */
  ping(signal) {
    return this.#enqueue(() => this.#call('ping', {}, signal))
  }

  /**
   * Environment report. Never repairs anything.
   * @param {Record<string, unknown>} args - worker arguments.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   */
  preflight(args, signal) {
    return this.#enqueue(() => this.#call('preflight', args, signal))
  }

  /**
   * Select the spectrum and write the MSP query.
   * @param {Record<string, unknown>} args - worker arguments.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   */
  prepareQuery(args, signal) {
    return this.#enqueue(() => this.#call('prepareQuery', args, signal))
  }

  /**
   * Parse a result file and write the hit table and report.
   * @param {Record<string, unknown>} args - worker arguments.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   */
  finalize(args, signal) {
    return this.#enqueue(() => this.#call('finalize', args, signal))
  }

  /**
   * Run one whole search under the exclusive slot.
   *
   * The callback receives the bridge so it can call `prepareQuery`/`finalize`, and
   * everything inside it is serialized against every other search. Prepare and
   * finalize are individually queued too; this outer lock exists because the NIST
   * working directory stays dirty for the whole sequence, not just per call.
   *
   * @template T
   * @param {(bridge: NistBridge) => Promise<T>} work - the sequence to run.
   * @returns {Promise<T>} the sequence's result.
   */
  withSearchSlot(work) {
    const run = this.#searchQueue.then(
      () => this.#runInSlot(work),
      () => this.#runInSlot(work),
    )
    this.#searchQueue = run.then(noop, noop)
    return run
  }

  /**
   * True while a search sequence holds the slot.
   *
   * `nist_check` does not take the slot, so a check run during a search sees the plugin's
   * own `nistms.exe` and would otherwise report it as a foreign instance.
   * @returns {boolean} whether a search is in flight.
   */
  get busy() {
    return this.#busy
  }

  /**
   * Run one sequence with the busy flag raised.
   * @template T
   * @param {(bridge: NistBridge) => Promise<T>} work - the sequence to run.
   * @returns {Promise<T>} the sequence's result.
   */
  async #runInSlot(work) {
    this.#busy = true
    try {
      return await work(this)
    } finally {
      this.#busy = false
    }
  }

  /** Terminate the worker and reject anything in flight. Idempotent. */
  async dispose() {
    this.#disposed = true
    await this.#kill('the plugin was disposed')
  }

  /**
   * Serialize one unit of work behind everything already queued.
   * @template T
   * @param {() => Promise<T>} work - the work to run.
   * @returns {Promise<T>} the work's result.
   */
  #enqueue(work) {
    const run = this.#queue.then(work, work)
    this.#queue = run.then(noop, noop)
    return run
  }

  /**
   * Send one request to a live worker.
   * @param {string} op - the worker operation name.
   * @param {Record<string, unknown>} args - JSON arguments for that operation.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   * @returns {Promise<Record<string, unknown>>} the decoded canonical value.
   */
  async #call(op, args, signal) {
    if (signal?.aborted === true) {
      throw new NistWorkerError('ABORTED', `'${op}' was cancelled before it started`)
    }
    const worker = await this.#ensureWorker()
    const merged = this.#options.defaults === undefined
      ? args
      : { ...this.#options.defaults, ...args }
    const value = await this.#exchange(worker, op, merged, signal)
    return /** @type {Record<string, unknown>} */ (value)
  }

  /**
   * Return the live worker, starting one when none is running.
   * @returns {Promise<object>} the live worker handle.
   */
  async #ensureWorker() {
    if (this.#disposed) {
      throw new NistWorkerError('DISPOSED', 'the NIST worker is no longer available')
    }
    if (this.#worker) return this.#worker
    const inFlight = this.#starting
    if (inFlight) {
      await inFlight
      return this.#requireWorker()
    }
    const attempt = this.#start()
    this.#starting = attempt
    try {
      await attempt
    } finally {
      this.#starting = undefined
    }
    return this.#requireWorker()
  }

  /** @returns {object} the live worker handle. */
  #requireWorker() {
    const worker = this.#worker
    if (!worker) {
      throw new NistWorkerError('WORKER_UNAVAILABLE', 'the NIST worker is not running')
    }
    return worker
  }

  /** Start the worker and complete the protocol handshake. */
  async #start() {
    await this.#spawnAndHandshake(this.pythonPath)
  }

  /**
   * Spawn the interpreter and confirm it answers `ping`.
   * @param {string} interpreter - the interpreter executable to run.
   */
  async #spawnAndHandshake(interpreter) {
    const worker = this.#options.spawn({
      argv: [interpreter, '-u', '-m', 'nist_bridge'],
      cwd: this.#options.pythonDir,
      graceMs: this.#options.graceMs,
    })
    if (worker.pid === -1) {
      throw new NistWorkerError('SPAWN_FAILED', `spawning '${interpreter}' failed`)
    }
    this.#worker = worker
    this.#stderr = []
    if (worker.stdout) {
      readLines(worker.stdout, (line) => this.#onLine(worker, line), () => this.#onOversizedLine(worker))
    }
    if (worker.stderr) {
      readLines(worker.stderr, (line) => this.#pushStderr(line), noop)
    }
    void worker.done.then(
      (outcome) => this.#onExit(worker, `exited with code ${outcome.exitCode === null ? 'null' : String(outcome.exitCode)}`),
      (error) => this.#onExit(worker, `failed: ${error instanceof Error ? error.message : String(error)}`),
    )

    const hello = await this.#exchange(worker, 'ping', {})
    const pymzml = hello.pymzml === true ? `pymzML ${String(hello.pymzmlVersion)}` : 'no pymzML (peak CSV only)'
    this.#options.onDiagnostic?.(
      `NIST worker ready: ${pymzml} (interpreter '${interpreter}')`,
    )
  }

  /**
   * Write one request frame and await its response.
   * @param {object} worker - the worker to send to.
   * @param {string} op - the worker operation name.
   * @param {Record<string, unknown>} args - JSON arguments for that operation.
   * @param {AbortSignal} [signal] - caller-owned cancellation.
   * @returns {Promise<unknown>} the decoded canonical value.
   */
  #exchange(worker, op, args, signal) {
    const stdin = worker.stdin
    if (!stdin) {
      return Promise.reject(new NistWorkerError('WORKER_NOT_RUNNING', 'the NIST worker has no stdin'))
    }
    const id = this.#nextId
    this.#nextId += 1
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.#settle(id, new NistWorkerError(
          'TIMEOUT',
          `the NIST worker did not answer '${op}' within ${this.#options.requestTimeoutMs} ms`,
        ))
        void this.#kill(`'${op}' exceeded its deadline`)
      }, this.#options.requestTimeoutMs)
      const onAbort = () => {
        this.#settle(id, new NistWorkerError('ABORTED', `'${op}' was cancelled`))
        void this.#kill(`'${op}' was cancelled`)
      }
      if (signal) signal.addEventListener('abort', onAbort, { once: true })
      this.#pending.set(id, {
        resolve,
        reject,
        timer,
        cleanup: () => signal?.removeEventListener('abort', onAbort),
      })
      stdin.write(`${JSON.stringify({ id, op, args })}\n`, (error) => {
        if (error) {
          this.#settle(id, new NistWorkerError('WRITE_FAILED', `writing to the NIST worker failed: ${error.message}`))
        }
      })
    })
  }

  /**
   * Resolve or reject one pending request and release its resources.
   * @param {number} id - the request id.
   * @param {Error} [error] - the failure to reject with; omitted to resolve.
   * @param {unknown} [value] - the value to resolve with.
   */
  #settle(id, error, value) {
    const pending = this.#pending.get(id)
    if (!pending) return
    this.#pending.delete(id)
    clearTimeout(pending.timer)
    pending.cleanup()
    if (error) pending.reject(error)
    else pending.resolve(value)
  }

  /**
   * Handle one response line from the worker.
   * @param {object} worker - the worker that produced it.
   * @param {string} line - the raw line.
   */
  #onLine(worker, line) {
    let frame
    try {
      frame = JSON.parse(line)
    } catch {
      this.#kill('the worker wrote a line that is not JSON')
      return
    }
    if (frame === null || typeof frame !== 'object' || typeof frame.id !== 'number') {
      this.#kill('the worker wrote a frame without a request id')
      return
    }
    if (frame.ok === true) {
      this.#settle(frame.id, undefined, frame.value)
      return
    }
    const error = frame.error ?? {}
    this.#settle(frame.id, new NistWorkerError(
      typeof error.code === 'string' ? error.code : 'WORKER_ERROR',
      typeof error.message === 'string' ? error.message : 'the NIST worker reported a failure',
    ))
  }

  /**
   * Kill a worker whose output cannot be trusted to stay in sync with requests.
   * @param {object} worker - the offending worker.
   */
  #onOversizedLine(worker) {
    void this.#kill('the worker wrote an oversized line, so the protocol is out of sync')
  }

  /**
   * Record one stderr line, keeping only the tail.
   * @param {string} line - the stderr line.
   */
  #pushStderr(line) {
    this.#stderr.push(line)
    if (this.#stderr.length > STDERR_TAIL_LINES) this.#stderr.shift()
  }

  /**
   * React to the worker exiting: fail everything pending and forget it.
   * @param {object} worker - the worker that exited.
   * @param {string} reason - why it exited.
   */
  #onExit(worker, reason) {
    if (this.#worker === worker) this.#worker = undefined
    const detail = this.#stderr.length > 0 ? `; stderr tail: ${this.#stderr.join(' | ')}` : ''
    const error = new NistWorkerError('WORKER_EXITED', `the NIST worker ${reason}${detail}`)
    for (const id of [...this.#pending.keys()]) this.#settle(id, error)
  }

  /**
   * Terminate the current worker, if any.
   * @param {string} reason - why it is being killed, for the diagnostic log.
   * @returns {Promise<void>} resolves once the process tree has exited.
   */
  async #kill(reason) {
    const worker = this.#worker
    this.#worker = undefined
    if (!worker) return
    const error = new NistWorkerError('WORKER_RESTARTED', `the NIST worker was restarted because ${reason}`)
    for (const id of [...this.#pending.keys()]) this.#settle(id, error)
    try {
      worker.terminate()
      await worker.waitForExit()
    } catch {
      // Termination is best-effort; the next request starts a fresh worker.
    }
  }
}
