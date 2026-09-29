/**
 * The model-facing tools this plugin contributes.
 *
 * Three tools, following the same convention as the sibling `dsh-ms`: the complete
 * data (hit table, report) goes to disk and only a bounded summary is rendered, so
 * a search that returns fifty hits does not flood the conversation.
 *
 * @module dsh-nist/tools
 */

import { isAbsolute, join, resolve } from 'node:path'

import { defineTool } from '@deepseek-ai/dsh-tools'

import { probeWritable, runSearch, cleanTransient, tryUnlink } from './runner.js'

/** Registered name of the environment check tool. */
export const CHECK_TOOL_NAME = 'nist_check'

/** Registered name of the search tool. */
export const SEARCH_TOOL_NAME = 'nist_search'

/** Registered name of the re-parse tool. */
export const PARSE_TOOL_NAME = 'nist_hits'

/** Cap on the rendered JSON so one call cannot flood the model's context. */
const MAX_RENDER_CHARS = 7000

/**
 * The unified output layout, shared with the sibling plugins.
 *
 * Every plugin writes under `<session workspace>/output/<its own name>`, so one workspace can
 * hold the whole chain — a conversion, this library search and the judgement — without the
 * three mixing into one directory or claiming a root of their own. This plugin's directory is
 * `dsh-nist`; `dsh-ms` and `dsh-gate` use their own names for the same level.
 */
const OUTPUT_ROOT_NAME = 'output'
const OUTPUT_SUBDIR = 'dsh-nist'

/**
 * This plugin's default output directory inside one session workspace.
 * @param {string} workspace - the session workspace.
 * @returns {string} an absolute directory (not guaranteed to exist).
 */
function pluginOutputDir(workspace) {
  return join(workspace, OUTPUT_ROOT_NAME, OUTPUT_SUBDIR)
}

/**
 * Reject the empty and whitespace-only paths the parameter schema cannot express.
 * @param {string} value - the candidate path.
 * @param {string} tool - the tool name, for the message.
 * @returns {string} the trimmed path.
 */
function requirePath(value, tool) {
  const trimmed = value.trim()
  if (trimmed.length === 0) {
    throw new Error(`${tool} needs a non-empty path.`)
  }
  return trimmed
}

/**
 * The calling session's workspace directory, when the call has one.
 * @param {object} exec - the tool execution identity.
 * @returns {string|undefined} the session workspace, or undefined outside a session.
 */
function sessionWorkspace(exec) {
  const cwd = exec?.agent?.session?.header?.cwd
  return typeof cwd === 'string' && cwd.length > 0 ? cwd : undefined
}

/**
 * Resolve where one call should write.
 *
 * Precedence matches `dsh-ms`: an explicit argument, then a directory pinned in
 * plugin config, then `<session workspace>/output/dsh-nist`.
 *
 * @param {Record<string, unknown>} args - validated tool arguments.
 * @param {object} exec - the tool execution identity.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned directory.
 * @returns {string|undefined} an absolute directory, or undefined outside a session.
 */
function outputDirArg(args, exec, configuredOutputDir) {
  if (typeof args.outputDir === 'string' && args.outputDir.trim() !== '') {
    const value = args.outputDir.trim()
    const workspace = sessionWorkspace(exec)
    if (workspace !== undefined && !isAbsolute(value)) return resolve(workspace, value)
    return value
  }
  if (configuredOutputDir !== undefined) return configuredOutputDir
  const workspace = sessionWorkspace(exec)
  return workspace === undefined ? undefined : pluginOutputDir(workspace)
}

/**
 * Render one worker value as a headline plus bounded JSON.
 * @param {string} headline - one line summarizing the result.
 * @param {unknown} value - the canonical value.
 * @returns {Array<{type: 'text', text: string}>} one text content block.
 */
function renderValue(headline, value) {
  const text = JSON.stringify(value, null, 2)
  const body = text.length > MAX_RENDER_CHARS
    ? `${text.slice(0, MAX_RENDER_CHARS)}\n... truncated (${text.length} chars total); the complete `
      + 'data is in the files named by the paths in this payload.'
    : text
  return [{ type: 'text', text: `${headline}\n${body}` }]
}

/**
 * The deployment's runtime layout, resolved once at composition.
 * @typedef {object} NistConfig
 * @property {string} programPath - path to the runtime copy's `nistms.exe`.
 * @property {string} workDir - the runtime copy directory (the automation root).
 * @property {string} [iniPath] - the runtime copy's `nistms.ini`; defaults to `<workDir>/nistms.ini`.
 * @property {string[]} libraryDirs - the library directories to verify (read-only).
 * @property {string} spectrumType - `ei` or `msms`.
 * @property {number} topN - hits the report asks for.
 * @property {number} searchTimeoutS - bound on the wait for the completion signal.
 * @property {string} [winIniPath] - `WIN.INI`, read for the WorkDir32 context line only.
 */

/**
 * Build the shared worker arguments that every call inherits from the deployment.
 * @param {NistConfig} config - the deployment configuration.
 * @returns {Record<string, unknown>} the argument fragment.
 */
function layoutArgs(config) {
  return {
    programPath: config.programPath,
    workDir: config.workDir,
    iniPath: config.iniPath ?? join(config.workDir, 'nistms.ini'),
    libraryDirs: config.libraryDirs,
    spectrumType: config.spectrumType,
    topN: config.topN,
    ...config.winIniPath === undefined ? {} : { winIni: config.winIniPath },
  }
}

/**
 * Build the environment check tool.
 * @param {import('./bridge.js').NistBridge} bridge - the worker handle.
 * @param {NistConfig} config - the deployment configuration.
 * @returns {object} a registry-ready tool definition.
 */
export function checkTool(bridge, config) {
  return defineTool({
    name: CHECK_TOOL_NAME,
    description:
      'Report whether this machine can run a NIST MS Search match, without searching anything. '
      + 'Checks the runtime program copy, that workDir really is the program directory, that the INI '
      + 'being checked is the one the automation reads, the profile (EI vs Tandem) against the '
      + 'requested spectrum type, Automatic Search On, the hit ceiling, the library directories, and '
      + 'whether another '
      + 'NIST instance is running (a probe that cannot answer is reported as a warning, never as a '
      + 'pass). It never changes any NIST setting: an unusable environment is '
      + 'reported, not repaired. Run this first when a search returns no hits.',
    parameters: {
      spectrumType: {
        type: 'string',
        enum: ['ei', 'msms'],
        description:
          "Which spectrum type to verify against. 'ei' needs a Mode=1/Type=1 profile and a "
          + "nominal-mass library (GC-EI); 'msms' needs Mode=2/Type=6 and an accurate-mass library. "
          + 'A mismatch here returns "No Hits found" for every spectrum, including references, with '
          + 'no error message.',
      },
      topN: {
        type: 'integer',
        description: 'Hits the report will ask for, checked against the profile\'s "Hits to Print".',
      },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => {
        const failed = value.checks.filter((check) => check.status === 'fail')
        const headline = value.ok
          ? `NIST environment ready (${value.checks.length} checks passed, `
            + `${value.checks.filter((c) => c.status === 'warn').length} warning(s))`
          : `NIST environment NOT ready: ${failed.length} check(s) failed`
        return renderValue(headline, value)
      },
    },
    execute: async (args, exec) => {
      const spectrumType = args.spectrumType ?? config.spectrumType
      const topN = args.topN ?? config.topN
      const probe = probeWritable(config.workDir)
      const report = await bridge.preflight({
        ...layoutArgs(config),
        spectrumType,
        topN,
        workDirWritable: probe.writable,
        ...probe.error === undefined ? {} : { workDirProbeError: probe.error },
      }, exec.signal)
      return report
    },
  })
}

/**
 * Build the search tool: select a spectrum, query NIST, and report.
 * @param {import('./bridge.js').NistBridge} bridge - the worker handle.
 * @param {NistConfig} config - the deployment configuration.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory.
 * @param {{spawn: (spec: object) => object, onDiagnostic?: (message: string) => void}} runtime
 *   - the process seam and diagnostics.
 * @returns {object} a registry-ready tool definition.
 */
export function searchTool(bridge, config, configuredOutputDir, runtime) {
  return defineTool({
    name: SEARCH_TOOL_NAME,
    description:
      'Match a mass spectrum against the NIST libraries with NIST\'s own search engine, and produce '
      + 'a human/agent readable report plus a complete hit table on disk. '
      + 'Input is an mzML file (needs retentionTimeMin) or a peak CSV written by dsh-ms `ms_spectrum` '
      + '(the file already holds one spectrum). '
      + 'Set spectrumType="ei" for GC-EI / nominal-mass data and "msms" for accurate-mass MS/MS, '
      + 'which additionally requires a precursor m/z: it is read from the mzML precursor list, and if '
      + 'the file does not record one you must pass precursorMz — a value is never guessed. '
      + 'The NIST search runs in a dedicated runtime copy of the program, so the real NIST '
      + 'installation is never written to. Cancelling the call stops the NIST instance it started '
      + '(within one poll interval) instead of leaving it running.',
    parameters: {
      source: {
        type: 'string',
        required: true,
        description:
          'Path to an mzML file (as produced by dsh-ms `ms_convert`) or to a peak CSV with '
          + '"mz,intensity" columns (as produced by `ms_spectrum`). The format is detected from the '
          + 'file content, not the extension. Pass an ABSOLUTE path: a relative path is not resolved '
          + 'against the caller\'s directory but against the worker directory, and the error for a '
          + 'path that is not there does not say which directory was searched.',
      },
      spectrumType: {
        type: 'string',
        enum: ['ei', 'msms'],
        description: "Which library family to search. Defaults to the deployment's setting.",
      },
      retentionTimeMin: {
        type: 'number',
        description: 'Retention time in minutes. Required for mzML input, ignored for a peak CSV.',
      },
      mode: {
        type: 'string',
        enum: ['nearest', 'apex', 'window'],
        description:
          "'nearest' (default) takes the closest scan, 'apex' the most intense scan within windowMin, "
          + "'window' merges every scan in the window. A peak CSV only supports 'nearest'. A window "
          + 'that spans more than one MS level is refused rather than merged: averaging a precursor '
          + 'scan together with product-ion scans would build a spectrum that was never acquired. '
          + 'Pass msLevel to pin the level, or narrow windowMin.',
      },
      windowMin: {
        type: 'number',
        description: 'Half-width of the apex search or merge window in minutes. Default 0.05.',
      },
      msLevel: {
        type: 'integer',
        description:
          'Restrict to this MS level (1 for EI/MS1, 2 for MS/MS product-ion scans). An "msms" search '
          + 'needs MS2 or higher: if the selection would be an MS1 scan it is refused with '
          + 'MS_LEVEL_NOT_MS2 rather than submitted, so pass msLevel=2 when the retention time is '
          + 'ambiguous between levels. (A peak CSV records no level at all; an "msms" search on one '
          + 'warns that it cannot verify the level.)',
      },
      precursorMz: {
        type: 'number',
        description:
          'Precursor m/z for an MS/MS search. Overrides the value read from the file. Required when '
          + 'the file records no precursor; never inferred.',
      },
      mzMin: { type: 'number', description: 'Keep only peaks at or above this m/z.' },
      mzMax: { type: 'number', description: 'Keep only peaks at or below this m/z.' },
      minIntensity: { type: 'number', description: 'Drop peaks weaker than this absolute intensity.' },
      minRelativePercent: {
        type: 'number',
        description:
          'Drop peaks below this percentage of the base peak before submitting. Useful for trimming '
          + 'a noisy EI spectrum; 0 or omitted keeps everything.',
      },
      mergeTolerance: {
        type: 'number',
        description: "m/z span treated as one peak in 'window' mode, in Da. Default 0.01.",
      },
      peakBudgetBytes: {
        type: 'integer',
        description:
          'Byte budget for the peak block of the submitted MSP query. Default 140000, which is the '
          + 'limit NIST states for a spectrum; the query is trimmed to fit by dropping the weakest '
          + 'peaks, and the report says how many went. Lower it to submit a smaller query, raise it '
          + 'only if you know the target library accepts more — NIST itself trims anything above its '
          + 'own limit, and that trim would not be reported.',
      },
      topN: {
        type: 'integer',
        description: 'How many hits the report shows. Cannot exceed the profile\'s "Hits to Print".',
      },
      outputDir: {
        type: 'string',
        description:
          "Directory for the query MSP, hit table and report. Defaults to the calling session's "
          + 'workspace, under output/dsh-nist; a relative path resolves against that workspace.',
      },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => {
        const summary = value.summary ?? {}
        const source = value.query?.source ?? ''
        // Three outcomes, not two. "The parser did not understand the hit lines" is not
        // "the library had nothing": reporting it as no-hits would invent a negative
        // finding out of a format gap.
        const headline = summary.hitsMayBeLost
          ? `NIST: ${summary.unparsedLines} line(s) of the result file were not understood — `
            + 'hits may have been lost; check the archived result file'
          : summary.noHits || summary.hitCount === 0
            ? `NIST: no hits for '${source}' (${summary.recognized ? 'search completed' : 'no usable result file'})`
            : `NIST top hit for '${source}': ${summary.topHits?.[0]?.name ?? '?'} `
              + `(Match ${summary.topHits?.[0]?.match ?? '?'}, ${summary.hitCount} hit(s))`
        return renderValue(headline, value)
      },
    },
    execute: async (args, exec) => {
      const outputDir = outputDirArg(args, exec, configuredOutputDir)
      const spectrumType = args.spectrumType ?? config.spectrumType
      const topN = args.topN ?? config.topN

      // One search at a time: the NIST working directory has fixed file names, and
      // the whole prepare/search/finalize sequence depends on them.
      return bridge.withSearchSlot(async (slot) => {
        const prepareArgs = {
          source: requirePath(args.source, SEARCH_TOOL_NAME),
          spectrumType,
          topN,
          ...outputDir === undefined ? {} : { scratchDir: outputDir },
          ...args.retentionTimeMin === undefined ? {} : { retentionTimeMin: args.retentionTimeMin },
          ...args.mode === undefined ? {} : { mode: args.mode },
          ...args.windowMin === undefined ? {} : { windowMin: args.windowMin },
          ...args.msLevel === undefined ? {} : { msLevel: args.msLevel },
          ...args.precursorMz === undefined ? {} : { precursorMz: args.precursorMz },
          ...args.mzMin === undefined ? {} : { mzMin: args.mzMin },
          ...args.mzMax === undefined ? {} : { mzMax: args.mzMax },
          ...args.minIntensity === undefined ? {} : { minIntensity: args.minIntensity },
          ...args.minRelativePercent === undefined ? {} : { minRelativePercent: args.minRelativePercent },
          ...args.mergeTolerance === undefined ? {} : { mergeTolerance: args.mergeTolerance },
          ...args.peakBudgetBytes === undefined ? {} : { peakBudgetBytes: args.peakBudgetBytes },
        }
        const prepared = await slot.prepareQuery(prepareArgs, exec.signal)

        // The runtime profile is recorded in the report's snapshot: the same
        // spectrum under a different profile returns different hits, so a result
        // without it cannot be explained.
        const probe = probeWritable(config.workDir)
        if (!probe.writable) {
          throw new Error(
            `dsh-nist: the NIST runtime directory '${config.workDir}' is not writable `
            + `(${probe.error ?? 'unknown error'}). The search writes its locator and result files `
            + 'there; grant the plugin access to that directory.',
          )
        }
        const preflightReport = await slot.preflight({
          ...layoutArgs(config),
          spectrumType,
          topN,
          workDirWritable: true,
        }, exec.signal)
        // The worker serializes the report, so warnings and failures are derived
        // from `checks` rather than read as properties (the Python dataclass has
        // convenience accessors that do not survive JSON).
        const failures = preflightReport.checks.filter((check) => check.status === 'fail')
        if (failures.length > 0) {
          const listed = failures
            .map((check) => `- ${check.name}: ${check.detail}${check.fix ? ` (${check.fix})` : ''}`)
            .join('\n')
          const error = new Error(
            `dsh-nist: refusing to search because the environment is not ready:\n${listed}`,
          )
          error.preflight = preflightReport
          throw error
        }
        const preflightWarnings = preflightReport.checks
          .filter((check) => check.status === 'warn')
          .map((check) => `${check.name}: ${check.detail}`)

        const specPath = join(config.workDir, 'dsh-nist.filespec.fil')
        let run
        try {
          run = await runSearch({
            programPath: config.programPath,
            workDir: config.workDir,
            queryPath: prepared.queryPath,
            specPath,
            spawn: runtime.spawn,
            searchTimeoutS: config.searchTimeoutS,
            graceMs: config.graceMs,
            onDiagnostic: runtime.onDiagnostic,
            wait: runtime.wait,
            // Cancelling the call must stop the search, not just abandon it: the NIST
            // process and the search slot would otherwise stay occupied for the whole
            // timeout, and the next search would be refused as "already running".
            signal: exec.signal,
          })
        } catch (error) {
          // Keep the query that was submitted: without it the failure cannot be
          // reproduced. The runtime directory itself is left as the error describes.
          if (error?.extra !== undefined) error.extra.queryPath = prepared.queryPath
          throw error
        }

        let finalized = false
        try {
          const value = await slot.finalize({
            resultPath: run.resultPath,
            runId: prepared.runId,
            topN,
            query: prepared.query,
            snapshot: {
              ...prepared.snapshot,
              profile: preflightReport.profile,
              searchElapsedMs: run.elapsedMs,
              specLine: run.specLine,
            },
            topPeaks: prepared.topPeaks,
            warnings: [...(prepared.warnings ?? []), ...preflightWarnings],
            snapshotPath: prepared.snapshotPath,
            paths: {
              query: prepared.queryPath,
              hits: prepared.hitsPath,
              report: prepared.reportPath,
              result: run.resultPath,
              // NIST's own output is archived under the plugin's output directory,
              // because the runtime directory is cleaned once the run is done.
              resultCopy: prepared.resultCopyPath,
            },
          }, exec.signal)
          finalized = true
          return value
        } catch (error) {
          // Name the material a reader needs to re-parse or reproduce this run: the
          // query that was submitted, the result file, and the run id. Without them a
          // finalize failure is undebuggable.
          if (error !== null && typeof error === 'object') {
            error.extra = {
              ...(error.extra ?? {}),
              queryPath: prepared.queryPath,
              resultPath: run.resultPath,
              runId: prepared.runId,
            }
          }
          throw error
        } finally {
          // Remove only this plugin's transient files; NIST's own state files (the
          // .HLM, .WRN and database tables it writes) are left alone.
          cleanTransient(config.workDir, specPath)
          // The result file is removed only once it has been archived. A finalize that
          // failed wrote no archive, so deleting it here would destroy the only copy of
          // what NIST actually returned. If this removal itself fails, the next search
          // refuses with STALE_MARKER rather than reusing the file.
          if (finalized && typeof run?.resultPath === 'string') tryUnlink(run.resultPath)
        }
      })
    },
  })
}

/**
 * Build the re-parse tool: turn an existing result file into a report.
 * @param {import('./bridge.js').NistBridge} bridge - the worker handle.
 * @param {NistConfig} config - the deployment configuration.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory.
 * @returns {object} a registry-ready tool definition.
 */
export function parseTool(bridge, config, configuredOutputDir) {
  return defineTool({
    name: PARSE_TOOL_NAME,
    description:
      'Build a hit table and report from a NIST result file that already exists, without searching '
      + 'again. Use it to re-read an earlier search, or to turn a result file kept from a manual NIST '
      + 'run into the same report format. It never starts NIST.',
    parameters: {
      resultPath: {
        type: 'string',
        required: true,
        description: 'Path to a NIST result file (SRCRESLT.TXT) or any file in that format.',
      },
      topN: {
        type: 'integer',
        description: 'How many hits the report shows. Defaults to the deployment setting.',
      },
      outputDir: {
        type: 'string',
        description:
          "Directory for the hit table and report. Defaults to the calling session's workspace, "
          + 'under output/dsh-nist; a relative path resolves against that workspace.',
      },
      queryName: {
        type: 'string',
        description: 'Optional label for the report when the result file carries no query name.',
      },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => {
        const summary = value.summary ?? {}
        const headline = summary.hitsMayBeLost
          ? `Parsed NIST result: ${summary.unparsedLines} line(s) were not understood — `
            + 'hits may have been lost'
          : summary.hitCount === 0
            ? `Parsed NIST result: no hits (${summary.recognized ? 'search completed' : 'unrecognized file'})`
            : `Parsed NIST result: ${summary.hitCount} hit(s), top is ${summary.topHits?.[0]?.name ?? '?'}`
        return renderValue(headline, value)
      },
    },
    execute: async (args, exec) => {
      const outputDir = outputDirArg(args, exec, configuredOutputDir)
      const topN = args.topN ?? config.topN
      const runId = `parse-${Date.now().toString(36)}`
      // `outputDir` already IS this plugin's directory (`output/dsh-nist`), so no `nist` level
      // is added here: `nist_search` writes to the same root, which is what lets `nist_hits`
      // find the query and result files of an earlier run beside its own output.
      const root = outputDir
      const resultPath = requirePath(args.resultPath, PARSE_TOOL_NAME)
      return bridge.finalize({
        resultPath,
        runId,
        topN,
        query: { source: resultPath, note: args.queryName ?? 'parsed from an existing result file' },
        snapshot: { runId, source: resultPath, spectrumType: config.spectrumType, parsedOnly: true },
        paths: root === undefined
          ? { result: resultPath }
          : {
              result: resultPath,
              hits: join(root, 'hits', `${runId}.hits.csv`),
              report: join(root, 'reports', `${runId}.report.md`),
            },
      }, exec.signal)
    },
  })
}

/**
 * Build every tool this plugin contributes.
 * @param {import('./bridge.js').NistBridge} bridge - the worker handle.
 * @param {NistConfig} config - the deployment configuration.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory.
 * @param {{spawn: (spec: object) => object, onDiagnostic?: (message: string) => void}} runtime
 *   - the process seam and diagnostics.
 * @returns {object[]} registry-ready tool definitions.
 */
export function buildTools(bridge, config, configuredOutputDir, runtime) {
  return [
    checkTool(bridge, config),
    searchTool(bridge, config, configuredOutputDir, runtime),
    parseTool(bridge, config, configuredOutputDir),
  ]
}
