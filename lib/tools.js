/**
 * The model-facing tools this plugin contributes.
 *
 * Three tools that follow one convention: the complete
 * data (hit table, report) goes to disk and only a bounded summary is rendered, so
 * a search that returns fifty hits does not flood the conversation.
 *
 * The profile selector is deliberately two-level:
 *
 *   - ``profile="<name>"`` selects a deployment profile exactly;
 *   - ``profile="auto"`` asks the worker to decide from the file's acquisition metadata;
 *   - ``spectrumType`` remains a shorthand for "the only profile of this type".
 *
 * An ambiguous shorthand is refused rather than resolved by ordering: two Tandem
 * profiles (hr/lr) would otherwise be chosen by whichever happened to be declared first.
 *
 * @module dsh-nist/tools
 */

import { isAbsolute, join, resolve } from 'node:path'

import { defineTool } from '@deepseek-ai/dsh-tools'

import { AUTO_PROFILE, resolveConfig } from './config.js'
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
 * Accept either a resolved config (from `apply`) or a raw one (from a test or a
 * caller constructing a tool directly), so the tools never depend on construction
 * order for their profile map.
 * @param {object|undefined} config - the candidate config.
 * @returns {object} a config with `profiles`.
 */
function normalizedConfig(config) {
  return config?.resolved === true ? config : resolveConfig(config ?? {})
}

/**
 * The output layout: one root per workspace, one directory per producer.
 *
 * Every producer in a workspace writes under `<session workspace>/output/<its own name>`, so
 * one workspace can hold a whole chain of artifacts without them mixing into one directory
 * or each claiming a root of its own. This plugin's directory is `dsh-nist`.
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
 * Reject a count below its floor.
 *
 * The parameter schema DSL expresses types, enums and annotations — it has no numeric
 * bounds — so `topN=0` would otherwise reach the worker and produce a report whose headline
 * says "top hit: ?" over a non-empty hit list. The floor is enforced here instead.
 *
 * @param {unknown} value - the caller's value, or undefined when it was omitted.
 * @param {string} name - the parameter name, for the message.
 * @param {number} minimum - the smallest accepted value.
 * @returns {number|undefined} the value when it is acceptable.
 */
function requireAtLeast(value, name, minimum) {
  if (value === undefined) return undefined
  if (!Number.isInteger(value) || value < minimum) {
    throw toolError('BAD_ARG', `dsh-nist: ${name} must be an integer >= ${minimum}, got ${String(value)}.`)
  }
  return value
}

/**
 * Per-process sequence for `nist_hits` run ids.
 *
 * `Date.now()` alone is not unique: two parses in one message are dispatched in the same
 * millisecond, and the id is the file name of the hit table and the report — a collision
 * would replace the first run's artifacts while both callers still hold the same path.
 */
let parseRunSequence = 0

/**
 * A short, sortable, per-process unique id for one `nist_hits` run.
 * @param {number} [now] - milliseconds since the epoch; injectable for tests.
 * @returns {string} the run id.
 */
export function newParseRunId(now = Date.now()) {
  parseRunSequence += 1
  return `parse-${now.toString(36)}-${String(parseRunSequence).padStart(2, '0')}`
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
 * Precedence: an explicit argument, then a directory pinned in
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
 * A failure with a stable code, so tests and callers can branch on the kind.
 * @param {string} code - machine-readable code.
 * @param {string} message - human-readable explanation.
 * @param {object} [extra] - structured context.
 * @returns {Error} the error.
 */
function toolError(code, message, extra = undefined) {
  const error = new Error(message)
  error.code = code
  if (extra !== undefined) error.extra = extra
  return error
}

/** @param {object} profile @returns {string} a one-line label for messages. */
function profileLabel(profile) {
  return `${profile.name} (${profile.spectrumType}/${profile.libraryFamily ?? 'family not declared'})`
}

/** @param {object} config @returns {string} the deployed profiles, for an error. */
function deployedList(config) {
  return Object.values(config.profiles).map(profileLabel).join(', ')
}

/** @param {object} config @param {string} type @returns {object[]} profiles of one type. */
function profilesOfType(config, type) {
  return Object.values(config.profiles).filter((profile) => profile.spectrumType === type)
}

/**
 * Refuse a request that names a profile the deployment does not have.
 * @param {object} config - the resolved config.
 * @param {string} name - the requested name.
 * @returns {Error} the refusal.
 */
function profileUnknown(config, name) {
  return toolError(
    'PROFILE_UNKNOWN',
    `dsh-nist: profile '${name}' is not configured. Configured profiles: ${deployedList(config)}.`,
    { configured: Object.keys(config.profiles) },
  )
}

/**
 * The requested type/family has no deployed profile.
 * @param {object} config - the resolved config.
 * @param {string} type - the spectrum type the data needs.
 * @param {string|null|undefined} family - the library family the data suggests.
 * @param {object} [extra] - inference or query context.
 * @returns {Error} the refusal.
 */
function profileNotDeployed(config, type, family, extra = undefined) {
  const need = family ? `spectrumType='${type}', libraryFamily='${family}'` : `spectrumType='${type}'`
  return toolError(
    'PROFILE_NOT_DEPLOYED',
    `dsh-nist: no deployed profile matches the data (${need}).\n`
    + `Deployed profiles: ${deployedList(config)}.\n`
    + 'Build one with tools/prepare-runtime.ps1 (see README), add it under profiles:, and restart '
    + 'dsh. Auto will not fall back to a profile of another type or family: that would search a '
    + 'mismatched library and produce confident nonsense.',
    { required: { spectrumType: type, libraryFamily: family ?? null }, ...extra },
  )
}

/**
 * More than one profile matches a shorthand, so refuse instead of picking one.
 * @param {object[]} profiles - the matching profiles.
 * @param {string} type - the requested spectrum type.
 * @returns {Error} the refusal.
 */
function profileAmbiguous(profiles, type) {
  return toolError(
    'PROFILE_AMBIGUOUS',
    `dsh-nist: ${profiles.length} profiles have spectrumType='${type}' `
    + `(${profiles.map((profile) => profile.name).join(', ')}); pass profile=<name> to choose one.`,
    { candidates: profiles.map((profile) => profile.name) },
  )
}

/**
 * The caller supplied both selectors with different meanings.
 * @param {string} named - the profile name.
 * @param {string} type - the explicit spectrum type.
 * @param {string} profileType - the named profile's type.
 * @returns {Error} the refusal.
 */
function profileConflict(named, type, profileType) {
  return toolError(
    'PROFILE_CONFLICT',
    `dsh-nist: profile '${named}' has spectrumType='${profileType}', but spectrumType='${type}' was `
    + 'also passed. Pass only one selector: profile=<name> or spectrumType=<ei|msms>.',
    { profile: named, spectrumType: type },
  )
}

/**
 * Resolve an explicit (non-auto) selection before a search slot is taken.
 *
 * `profile="auto"` is returned as `{auto: true}`; every other path returns a profile.
 *
 * @param {object} config - the resolved config.
 * @param {Record<string, unknown>} args - the tool arguments.
 * @returns {{auto: true}|{profile: object}} the selection.
 */
function selectProfile(config, args) {
  const named = typeof args.profile === 'string' ? args.profile.trim() : ''
  const explicitType = typeof args.spectrumType === 'string' ? args.spectrumType.trim() : ''

  if (named === AUTO_PROFILE) {
    if (explicitType !== '') {
      throw toolError(
        'PROFILE_CONFLICT',
        'dsh-nist: profile="auto" decides the spectrum type from the data; passing spectrumType '
        + 'as well is contradictory. Pass only profile="auto" (or name a profile explicitly).',
      )
    }
    return { auto: true }
  }
  if (named !== '') {
    const profile = config.profiles[named]
    if (profile === undefined) throw profileUnknown(config, named)
    if (explicitType !== '' && profile.spectrumType !== explicitType) {
      throw profileConflict(named, explicitType, profile.spectrumType)
    }
    return { profile }
  }
  if (explicitType !== '') {
    const candidates = profilesOfType(config, explicitType)
    if (candidates.length === 0) throw profileNotDeployed(config, explicitType, undefined)
    if (candidates.length > 1) throw profileAmbiguous(candidates, explicitType)
    return { profile: candidates[0] }
  }
  return { profile: config.profiles[config.defaultProfile] }
}

/**
 * Match an inference result to a deployed profile (rules S1–S6 in the design doc).
 *
 * A profile that does not declare `libraryFamily` may be used only when it is the sole
 * candidate of its type; otherwise two profiles would be indistinguishable and the
 * caller must name one. The chosen profile is recorded with a warning when the family
 * was not verified.
 *
 * @param {object} config - the resolved config.
 * @param {object} inference - the worker's decision.
 * @param {string[]} warnings - receives "family not declared" notes.
 * @returns {object} the selected profile.
 */
function profileForInference(config, inference, warnings) {
  const type = inference.spectrumType
  const family = inference.libraryFamily ?? null
  const candidates = profilesOfType(config, type)
  if (candidates.length === 0) throw profileNotDeployed(config, type, family)

  if (family !== null) {
    const exact = candidates.filter((profile) => profile.libraryFamily === family)
    if (exact.length === 1) return exact[0]
    if (exact.length > 1) throw profileAmbiguous(exact, type)

    const otherDeclared = candidates.filter(
      (profile) => profile.libraryFamily !== undefined && profile.libraryFamily !== family,
    )
    const undeclared = candidates.filter((profile) => profile.libraryFamily === undefined)
    if (otherDeclared.length === 0 && undeclared.length === 1) {
      warnings.push(
        `profile '${undeclared[0].name}' does not declare libraryFamily; the inferred family `
        + `'${family}' is therefore unverified for that profile`,
      )
      return undeclared[0]
    }
    throw profileNotDeployed(config, type, family)
  }

  if (candidates.length === 1) {
    // The inference could not settle a family (R4d: an ESI MS2 with no analyzer recorded),
    // so this profile is chosen because it is the only one of its type, not because the
    // evidence points at it. Say so: a reader of the snapshot must be able to tell the two
    // apart, and the design doc promises this note.
    warnings.push(
      `the inference did not settle a library family; '${candidates[0].name}' was chosen `
      + 'because it is the only profile of its spectrum type, so its family is unverified',
    )
    return candidates[0]
  }
  throw profileAmbiguous(candidates, type)
}

/**
 * Append the deployed-profile list to an inference refusal from the worker.
 *
 * The worker knows the data; this layer knows the deployment. Neither message alone
 * tells the reader both "why the data does not fit" and "what could be built".
 *
 * @param {Error} error - the worker error.
 * @param {object} config - the resolved config.
 * @returns {Error} the decorated error.
 */
function decorateInferenceError(error, config) {
  if (error === null || typeof error !== 'object'
    || typeof error.code !== 'string' || !error.code.startsWith('INFERENCE_')) {
    return error
  }
  return toolError(
    error.code,
    `${error.message}\n\nDeployed profiles: ${deployedList(config)}.\n`
    + 'Auto will not fall back to another type or family; pass profile=<name> only if you know the '
    + 'data matches that library.',
    error.extra,
  )
}

/**
 * Build the shared worker arguments for one profile.
 * @param {object} profile - the selected profile.
 * @param {object} config - the resolved config (for WIN.INI context).
 * @returns {Record<string, unknown>} the argument fragment.
 */
function layoutArgs(profile, config) {
  const args = {
    programPath: profile.programPath,
    workDir: profile.workDir,
    iniPath: profile.iniPath,
    libraryDirs: profile.libraryDirs,
    spectrumType: profile.spectrumType,
    topN: profile.topN,
    profileName: profile.name,
    runtimeDir: profile.workDir,
  }
  // The declared family is what auto matches on, so the preflight compares it with the
  // libraries the INI actually lists (preflight.py `libraries-family`).
  if (profile.libraryFamily !== undefined) args.libraryFamily = profile.libraryFamily
  if (config.winIniPath !== undefined) args.winIni = config.winIniPath
  return args
}

/**
 * The profile facts and auto capabilities `nist_check` reports.
 * @param {object} config - the resolved config.
 * @returns {object[]} one entry per deployed profile.
 */
function profileSummaries(config) {
  return Object.values(config.profiles).map((profile) => ({
    name: profile.name,
    spectrumType: profile.spectrumType,
    libraryFamily: profile.libraryFamily ?? null,
    workDir: profile.workDir,
    iniPath: profile.iniPath,
    isDefault: profile.name === config.defaultProfile,
  }))
}

/**
 * What auto selection can choose on this deployment.
 * @param {object} config - the resolved config.
 * @returns {object} the capability summary.
 */
function autoCapabilities(config) {
  const profiles = Object.values(config.profiles)
  const types = [...new Set(profiles.map((profile) => profile.spectrumType))]
  const families = [...new Set(profiles.map((profile) => profile.libraryFamily).filter(Boolean))]
  return {
    available: true,
    types,
    families,
    note: profiles.length === 1
      ? `only '${profiles[0].name}' is deployed; auto can only choose it, and refuses data that does not match it`
      : `auto can choose among ${profiles.length} profiles: ${profiles.map((profile) => profile.name).join(', ')}`,
  }
}

/**
 * Build the environment check tool.
 * @param {import('./bridge.js').NistBridge} bridge - the worker handle.
 * @param {object} config - the deployment configuration.
 * @returns {object} a registry-ready tool definition.
 */
export function checkTool(bridge, rawConfig) {
  const config = normalizedConfig(rawConfig)
  return defineTool({
    name: CHECK_TOOL_NAME,
    description:
      'Report whether this machine can run a NIST MS Search match, without searching anything. '
      + 'Checks the selected profile\'s runtime program copy, that workDir really is the program '
      + 'directory, that the INI being checked is the one the automation reads, the profile '
      + '(EI vs Tandem) against the requested spectrum type, Automatic Search On, the hit ceiling, '
      + 'which libraries the profile lists, whether those libraries belong to the profile\'s own '
      + 'family (and to the family the profile declares for auto selection), which library '
      + 'directories were verified, the library root and its installed libraries, and whether '
      + 'another NIST instance is running (a probe that cannot answer is reported as a warning, '
      + 'never as a pass). It also lists every deployed profile and what auto selection can '
      + 'choose. It never changes any NIST setting: an unusable environment is reported, not '
      + 'repaired. Run this first when a search returns no hits.',
    parameters: {
      profile: {
        type: 'string',
        description:
          'Which configured profile to check. Omit to check the default profile. '
          + '"auto" is not accepted here: it needs a data file, so preview it with '
          + 'nist_search(profile="auto", dryRun=true).',
      },
      spectrumType: {
        type: 'string',
        enum: ['ei', 'msms'],
        description:
          'Shorthand for the only profile of this spectrum type. If more than one profile has that '
          + 'type, pass profile=<name> instead. \'ei\' needs a Mode=1/Type=1 profile; \'msms\' needs '
          + 'Mode=2/Type=6. A mismatch makes every search return "No Hits found" with no error.',
      },
      topN: {
        type: 'integer',
        description: 'Hits the report will ask for (at least 1), checked against the profile\'s "Hits to Print".',
      },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => {
        const failed = value.checks.filter((check) => check.status === 'fail')
        const headline = value.ok
          ? `NIST environment ready (${value.checks.length} checks passed, `
            + `${value.checks.filter((c) => c.status === 'warn').length} warning(s); `
            + `${value.profiles?.length ?? 0} profile(s) deployed)`
          : `NIST environment NOT ready: ${failed.length} check(s) failed`
        return renderValue(headline, value)
      },
    },
    execute: async (args, exec) => {
      if (typeof args.profile === 'string' && args.profile.trim() === AUTO_PROFILE) {
        throw toolError(
          'PROFILE_AUTO_NEEDS_SOURCE',
          'dsh-nist: nist_check cannot resolve profile="auto": auto selection needs a data file. '
          + 'Use nist_search(profile="auto", dryRun=true) to preview the decision.',
        )
      }
      const selection = selectProfile(config, args)
      const profile = selection.profile
      const topN = requireAtLeast(args.topN, 'topN', 1) ?? profile.topN
      const probe = probeWritable(profile.workDir)
      const preflightArgs = {
        ...layoutArgs(profile, config),
        spectrumType: profile.spectrumType,
        topN,
        workDirWritable: probe.writable,
      }
      if (probe.error !== undefined) preflightArgs.workDirProbeError = probe.error
      // A search in flight launches the very nistms.exe the concurrency probe looks for;
      // without this flag the check would tell the caller to "close NIST MS Search" about
      // this plugin's own process.
      if (bridge.busy === true) preflightArgs.selfSearchInProgress = true
      const report = await bridge.preflight(preflightArgs, exec.signal)
      const facts = report.profile ?? {}
      return {
        ...report,
        profiles: profileSummaries(config),
        auto: autoCapabilities(config),
        // The same facts live under `profile.*`; these top-level aliases exist because
        // "what is installed" is a deployment question, not a per-profile one.
        libraryRoot: facts.LibraryRoot ?? null,
        // `null` (not `[]`) when the library root could not be listed: "could not find out"
        // and "none installed" are different answers, and preflight.py deliberately keeps
        // them apart (installed_libraries returns None vs []).
        installedLibraries: facts.InstalledLibraryDirs ?? null,
      }
    },
  })
}

/**
 * Build the search tool: select a spectrum, query NIST, and report.
 * @param {import('./bridge.js').NistBridge} bridge - the worker handle.
 * @param {object} config - the deployment configuration.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory.
 * @param {{spawn: (spec: object) => object, onDiagnostic?: (message: string) => void}} runtime
 *   - the process seam and diagnostics.
 * @returns {object} a registry-ready tool definition.
 */
export function searchTool(bridge, rawConfig, configuredOutputDir, runtime) {
  const config = normalizedConfig(rawConfig)
  return defineTool({
    name: SEARCH_TOOL_NAME,
    description:
      'Match a mass spectrum against the NIST libraries with NIST\'s own search engine, and produce '
      + 'a human/agent readable report plus a complete hit table on disk. '
      + 'Input is an mzML file (needs retentionTimeMin) or a peak CSV holding one spectrum '
      + 'with "mz,intensity" columns. '
      + 'Set spectrumType="ei" for GC-EI / nominal-mass data and "msms" for accurate-mass MS/MS, '
      + 'which additionally requires a precursor m/z: it is read from the mzML precursor list, and if '
      + 'the file does not record one you must pass precursorMz — a value is never guessed. '
      + 'profile="auto" selects the profile from the file\'s ionization type, analyzer, instrument '
      + 'model, scan level and precursor, and refuses (with the evidence) when the data does not fit '
      + 'a supported search; dryRun=true previews that decision without starting NIST. '
      + 'Every search also reads the mzML header and records it as `acquisition` in the result, the '
      + 'report and the snapshot — instrument model, ionization, analyzers, and every source file the '
      + 'file lists (with the one the run actually points at) — so a report can be interpreted '
      + 'afterwards. An explicit spectrumType reads it too; only the inference is limited to auto. '
      + 'A spectrum too thin to be a library query is refused before anything is written: one '
      + 'peak (the shape of an MRM/SRM or SIM scan, which holds a single product ion) and 2-4 '
      + 'peaks are both refused as SPECTRUM_TOO_SPARSE, and allowSparse=true submits one anyway. '
      + 'The NIST search runs in a dedicated runtime copy of the program, so the real NIST '
      + 'installation is never written to. Cancelling the call stops the NIST instance it started '
      + '(within one poll interval) instead of leaving it running.',
    parameters: {
      source: {
        type: 'string',
        required: true,
        description:
          'Path to an mzML file or to a peak CSV with '
          + '"mz,intensity" columns. The format is detected from the '
          + 'file content, not the extension. Pass an ABSOLUTE path: a relative path is not resolved '
          + 'against the caller\'s directory but against the worker directory, and the error for a '
          + 'path that is not there does not say which directory was searched.',
      },
      profile: {
        type: 'string',
        description:
          'Which configured NIST profile to search. A name selects that profile exactly. '
          + '"auto" decides from the file\'s acquisition metadata (ionization type, analyzer, ms '
          + 'level, precursor); it refuses rather than falling back when the data does not fit. '
          + 'Omit to use the deployment default.',
      },
      spectrumType: {
        type: 'string',
        enum: ['ei', 'msms'],
        description:
          'Shorthand for the only profile of this spectrum type. If more than one profile has that '
          + 'type, pass profile=<name>. Cannot be combined with profile="auto".',
      },
      dryRun: {
        type: 'boolean',
        description:
          'Resolve the profile and run the environment preflight, but do not launch NIST. Returns '
          + 'the selected profile, the inference (for auto), the checks, and the query path. Useful '
          + 'for previewing auto selection before a real search.',
      },
      allowSparse: {
        type: 'boolean',
        description:
          'Submit a spectrum of 1-4 peaks anyway. A library match needs several fragment ions to '
          + 'compare: a single peak is the shape of an MRM/SRM (or SIM) acquisition, where every '
          + 'scan holds one product ion, and it is refused as SPECTRUM_TOO_SPARSE before any query '
          + 'is written; 2-4 peaks (after the filters and the peak budget) are refused the same way '
          + 'for being too sparse. Set this only when you know such a spectrum should still be '
          + 'submitted. Default false.',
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
          'Byte budget for the peak block of the submitted MSP query (at least 1000). Default '
          + '140000, which is the limit NIST states for a spectrum; the query is trimmed to fit by '
          + 'dropping the weakest peaks, and the report says how many went. Lower it to submit a '
          + 'smaller query, raise it only if you know the target library accepts more — NIST itself '
          + 'trims anything above its own limit, and that trim would not be reported.',
      },
      topN: {
        type: 'integer',
        description: 'How many hits the report shows (at least 1). Cannot exceed the profile\'s "Hits to Print".',
      },
      name: {
        type: 'string',
        description:
          'Query name written into the MSP and shown in the report. Omit to use "file, RT, MS level", '
          + 'which is what makes a run traceable back to its scan.',
      },
      methodJson: {
        type: 'string',
        description:
          'Optional path to the `<stem>.method.json` an upstream converter wrote beside the mzML '
          + '(dsh-ms writes it). It is read, its sha256 is recorded, and the report prints it in '
          + 'section 1 together with the method status, identity name and file hashes — mzML carries '
          + 'no LC method, so without this the report cannot say which gradient/column the spectrum '
          + 'came from. A missing or unreadable file is refused (METHOD_SNAPSHOT_MISSING / '
          + 'METHOD_SNAPSHOT_UNREADABLE), never attached as an empty block.',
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
        if (value.dryRun === true) {
          const profile = value.profile ?? {}
          const inference = value.inference ?? {}
          const verdict = inference.verdict ? `; inference ${inference.verdict}` : ''
          return renderValue(
            value.ok === false
              ? `NIST dry run NOT ready: '${profile.name ?? '?'}' would be used `
                + `(${profile.spectrumType ?? '?'}/${profile.libraryFamily ?? 'family not declared'})`
                + verdict
                + `; ${value.failures?.length ?? 0} check(s) failed`
              : `NIST dry run: would use '${profile.name ?? '?'}' `
                + `(${profile.spectrumType ?? '?'}/${profile.libraryFamily ?? 'family not declared'})`
                + verdict,
            value,
          )
        }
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
      // Floors the schema DSL cannot express (it has no numeric bounds). Checked before the
      // slot is taken, so a bad count neither writes a query nor holds the search lock.
      requireAtLeast(args.topN, 'topN', 1)
      requireAtLeast(args.peakBudgetBytes, 'peakBudgetBytes', 1000)
      // Explicit selection is resolved before the slot: a bad name must not write a query
      // or take the open-search lock. Auto needs the selected scan, so it resolves inside.
      const selection = selectProfile(config, args)
      const dryRun = args.dryRun === true

      return bridge.withSearchSlot(async (slot) => {
        // Built by assignment rather than by spreading five conditionals: `...x === undefined
        // ? {} : {...}` is valid JavaScript only because `===` binds tighter than `?:`, which
        // makes the intent hard to read for no benefit.
        const prepareArgs = (spectrumType, topN) => {
          const request = {
            source: requirePath(args.source, SEARCH_TOOL_NAME),
            spectrumType,
            topN,
            // A dry run still has to reach the decision it previews, so the worker is told it
            // is a preview: it warns instead of refusing a spectrum a real search would reject.
            preview: dryRun,
            allowSparse: args.allowSparse === true,
          }
          if (outputDir !== undefined) request.scratchDir = outputDir
          for (const key of [
            'retentionTimeMin', 'mode', 'windowMin', 'msLevel', 'precursorMz', 'mzMin', 'mzMax',
            'minIntensity', 'minRelativePercent', 'mergeTolerance', 'peakBudgetBytes', 'name',
            'methodJson',
          ]) {
            if (args[key] !== undefined) request[key] = args[key]
          }
          return request
        }

        let prepared
        let profile
        let requestedProfile
        const inferenceWarnings = []

        if (selection.auto === true) {
          requestedProfile = AUTO_PROFILE
          try {
            prepared = await slot.prepareQuery(
              prepareArgs(AUTO_PROFILE, args.topN ?? config.topN),
              exec.signal,
            )
          } catch (error) {
            throw decorateInferenceError(error, config)
          }
          if (prepared?.inference?.spectrumType === undefined || prepared?.queryPath === undefined) {
            throw toolError(
              'INFERENCE_REFUSED',
              'dsh-nist: auto selection returned no usable decision, so no profile was chosen.',
              { inference: prepared?.inference ?? null, queryPath: prepared?.queryPath ?? null },
            )
          }
          try {
            profile = profileForInference(config, prepared.inference, inferenceWarnings)
          } catch (error) {
            if (error !== null && typeof error === 'object') {
              error.extra = {
                ...(error.extra ?? {}),
                inference: prepared.inference,
                queryPath: prepared.queryPath,
              }
              error.message += `\nQuery written (evidence): '${prepared.queryPath}'.`
            }
            throw error
          }
        } else {
          profile = selection.profile
          requestedProfile = typeof args.profile === 'string' && args.profile.trim() !== ''
            ? args.profile.trim()
            : (typeof args.spectrumType === 'string' && args.spectrumType.trim() !== ''
              ? args.spectrumType.trim()
              : 'default')
          prepared = await slot.prepareQuery(
            prepareArgs(profile.spectrumType, args.topN ?? profile.topN),
            exec.signal,
          )
        }

        const topN = args.topN ?? profile.topN
        const probe = probeWritable(profile.workDir)
        if (!probe.writable) {
          throw new Error(
            `dsh-nist: the NIST runtime directory '${profile.workDir}' is not writable `
            + `(${probe.error ?? 'unknown error'}). The search writes its locator and result files `
            + 'there; grant the plugin access to that directory.',
          )
        }

        const preflightReport = await slot.preflight({
          ...layoutArgs(profile, config),
          spectrumType: profile.spectrumType,
          topN,
          workDirWritable: true,
        }, exec.signal)
        // The worker serializes the report, so warnings and failures are derived
        // from `checks` rather than read as properties (the Python dataclass has
        // convenience accessors that do not survive JSON).
        const failures = preflightReport.checks.filter((check) => check.status === 'fail')
        const preflightWarnings = preflightReport.checks
          .filter((check) => check.status === 'warn')
          .map((check) => `${check.name}: ${check.detail}`)

        if (dryRun) {
          // A dry run exists to show what auto would pick and why. Throwing on a failing
          // preflight would discard exactly the payload the caller came for, so the failure is
          // reported *in* the result (`ok:false` + `failures`); a real search below still
          // refuses before NIST is launched.
          return {
            dryRun: true,
            ok: failures.length === 0,
            runId: prepared.runId,
            requestedProfile,
            profile: {
              name: profile.name,
              spectrumType: profile.spectrumType,
              libraryFamily: profile.libraryFamily ?? null,
              workDir: profile.workDir,
              iniPath: profile.iniPath,
            },
            inference: prepared.inference ?? null,
            // The acquisition facts are read for every search, not only for `auto`; the
            // dry run shows them so "what did it read from the header" is answerable
            // before NIST is ever launched.
            query: prepared.query ?? null,
            checks: preflightReport.checks,
            failures: failures.map((check) => ({
              name: check.name,
              detail: check.detail,
              fix: check.fix,
            })),
            queryPath: prepared.queryPath,
            warnings: [...(prepared.warnings ?? []), ...preflightWarnings, ...inferenceWarnings],
          }
        }

        if (failures.length > 0) {
          const listed = failures
            .map((check) => `- ${check.name}: ${check.detail}${check.fix ? ` (${check.fix})` : ''}`)
            .join('\n')
          // A missing library is a different repair from "Automatic Search Off": name
          // it, so the caller is not sent to the wrong setting.
          const libraryFailure = failures.find((check) => check.name === 'libraries')
          const error = new Error(
            `dsh-nist: refusing to search because the environment is not ready (profile `
            + `'${profile.name}'):\n${listed}`
            + (libraryFailure
              ? '\nThe profile library is missing or unusable: correct libraryDirs or rebuild '
                + 'that profile.'
              : ''),
          )
          error.code = libraryFailure ? 'LIBRARY_MISSING' : 'PREFLIGHT_FAILED'
          error.preflight = preflightReport
          throw error
        }

        const specPath = join(profile.workDir, 'dsh-nist.filespec.fil')
        let run
        try {
          run = await runSearch({
            programPath: profile.programPath,
            workDir: profile.workDir,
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
              requestedProfile,
              // The report may use a profile-level topN that differs from the pre-auto
              // default; the snapshot must state the value that was actually applied.
              requestedTopN: topN,
              profile: preflightReport.profile,
              ...prepared.inference === undefined || prepared.inference === null
                ? {}
                : { inference: prepared.inference },
              searchElapsedMs: run.elapsedMs,
              specLine: run.specLine,
            },
            topPeaks: prepared.topPeaks,
            warnings: [...(prepared.warnings ?? []), ...preflightWarnings, ...inferenceWarnings],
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
          if (value !== null && typeof value === 'object' && value.query === undefined) {
            // The headline names the source. A worker from before this field existed still
            // returns a complete result, so fill it here rather than rendering "for ''".
            value.query = prepared.query
          }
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
          cleanTransient(profile.workDir, specPath)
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
 * @param {object} config - the deployment configuration.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory.
 * @returns {object} a registry-ready tool definition.
 */
export function parseTool(bridge, rawConfig, configuredOutputDir) {
  const config = normalizedConfig(rawConfig)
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
      const topN = requireAtLeast(args.topN, 'topN', 1) ?? config.topN
      const runId = newParseRunId()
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
        // No `spectrumType` here: this tool parses a file it did not acquire, so the
        // deployment's default profile type says nothing about it. Recording it would put a
        // fact in the snapshot that a reader could mistake for a property of the data.
        snapshot: { runId, source: resultPath, parsedOnly: true },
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
 * @param {object} config - the deployment configuration.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory.
 * @param {{spawn: (spec: object) => object, onDiagnostic?: (message: string) => void}} runtime
 *   - the process seam and diagnostics.
 * @returns {object[]} registry-ready tool definitions.
 */
export function buildTools(bridge, config, configuredOutputDir, runtime) {
  const normalized = normalizedConfig(config)
  return [
    checkTool(bridge, normalized),
    searchTool(bridge, normalized, configuredOutputDir, runtime),
    parseTool(bridge, normalized, configuredOutputDir),
  ]
}
