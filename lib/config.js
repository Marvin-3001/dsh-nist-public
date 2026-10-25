/**
 * Deployment-config resolution for the NIST plugin.
 *
 * Kept in its own module so the tools can normalize a raw config when they are
 * constructed directly (the tests do this) without importing the plugin entry point,
 * which would create a cycle.
 *
 * @module dsh-nist/config
 */

import { existsSync, statSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'

/** Spectrum types the plugin understands. */
export const SPECTRUM_TYPES = ['ei', 'msms']

/** The profile-name value reserved for data-driven selection. */
export const AUTO_PROFILE = 'auto'

/** Library families the auto rule can emit. */
export const KNOWN_LIBRARY_FAMILIES = ['mainlib', 'hr', 'lr', 'apci']

/** Default bound on the wait for NIST's completion signal. */
const DEFAULT_SEARCH_TIMEOUT_S = 300

/** Default grace period for terminating a worker's process tree. */
const DEFAULT_GRACE_MS = 5000

/** Default bound on one worker request. */
const DEFAULT_REQUEST_TIMEOUT_MS = 900_000

/**
 * Compare two directories the way this platform does.
 * @param {string} a - first directory.
 * @param {string} b - second directory.
 * @returns {boolean} true when both name the same directory.
 */
function sameDirectory(a, b) {
  const left = resolve(a)
  const right = resolve(b)
  return process.platform === 'win32' ? left.toLowerCase() === right.toLowerCase() : left === right
}

/** @param {unknown} value @returns {string|undefined} a trimmed non-empty string. */
function trimmed(value) {
  return typeof value === 'string' && value.trim() !== '' ? value.trim() : undefined
}

/**
 * Resolve and validate one NIST profile.
 * @param {Record<string, unknown>} entry - the profile's config object.
 * @param {string} profileName - the name it is registered under.
 * @param {number} globalTopN - the config-level default hit count.
 * @returns {object} the normalized profile.
 */
function resolveProfileEntry(entry, profileName, globalTopN) {
  if (entry === null || typeof entry !== 'object' || Array.isArray(entry)) {
    throw new Error(`dsh-nist: profile '${profileName}' must be an object.`)
  }
  const programPath = trimmed(entry.programPath)
  if (programPath === undefined) {
    throw new Error(
      `dsh-nist: programPath is required (profile '${profileName}'). Point it at nistms.exe inside a `
      + 'runtime copy of the NIST program directory (see README), not at the installation itself.',
    )
  }
  if (!existsSync(programPath)) {
    throw new Error(
      `dsh-nist: programPath '${programPath}' does not exist (profile '${profileName}'). Build the `
      + 'runtime copy first: copy every top-level file of the NIST program directory except the '
      + 'library subdirectories.',
    )
  }
  if (programPath.toLowerCase().endsWith('nistms$.exe')) {
    throw new Error(
      `dsh-nist: programPath points at nistms$.exe (profile '${profileName}'), a launcher for the `
      + 'single-instance hand-off to an already-running instance. Use nistms.exe, which carries the '
      + 'automation implementation this plugin drives.',
    )
  }

  const workDir = trimmed(entry.workDir) ?? dirname(programPath)
  if (!existsSync(workDir) || !statSync(workDir).isDirectory()) {
    throw new Error(`dsh-nist: workDir '${workDir}' is not a directory (profile '${profileName}').`)
  }

  const programDir = dirname(programPath)
  if (!sameDirectory(workDir, programDir)) {
    throw new Error(
      `dsh-nist: workDir '${workDir}' is not the directory programPath lives in `
      + `('${programDir}') (profile '${profileName}'). The automation reads its locator from the `
      + 'program directory, so workDir must be that same directory — normally the runtime copy '
      + 'itself. Note that this is NOT the directory the NIST manual names for WorkDir32: point '
      + 'workDir at the runtime copy.',
    )
  }

  const iniPath = trimmed(entry.iniPath)
  if (iniPath !== undefined && !sameDirectory(dirname(iniPath), workDir)) {
    throw new Error(
      `dsh-nist: iniPath '${iniPath}' is not inside workDir '${workDir}' (profile '${profileName}'). `
      + `The runtime copy's own nistms.ini is what the automation reads; point iniPath at `
      + `'${join(workDir, 'nistms.ini')}' or omit the key to use that default.`,
    )
  }

  const libraryDirs = Array.isArray(entry.libraryDirs)
    ? entry.libraryDirs.filter((item) => typeof item === 'string' && item.trim() !== '').map((item) => item.trim())
    : []
  if (libraryDirs.length === 0) {
    throw new Error(
      `dsh-nist: libraryDirs is required (profile '${profileName}'). List the NIST library directories `
      + 'to verify (they are read-only to this plugin) — normally the library directory the profile '
      + 'searches, which contains LIBSIGN.MSD.',
    )
  }

  const spectrumType = trimmed(entry.spectrumType) ?? 'ei'
  if (!SPECTRUM_TYPES.includes(spectrumType)) {
    throw new Error(
      `dsh-nist: spectrumType must be one of ${SPECTRUM_TYPES.join(', ')}, got '${spectrumType}' `
      + `(profile '${profileName}').`,
    )
  }

  const declaredFamily = trimmed(entry.libraryFamily)
  // EI has exactly one family in NIST's EI libraries; Tandem has three. A legacy EI
  // profile that omits libraryFamily is therefore not ambiguous.
  const libraryFamily = declaredFamily ?? (spectrumType === 'ei' ? 'mainlib' : undefined)

  const topN = Number.isInteger(entry.topN) && entry.topN > 0 ? entry.topN : globalTopN
  return {
    name: profileName,
    spectrumType,
    programPath,
    workDir,
    iniPath: iniPath ?? join(workDir, 'nistms.ini'),
    libraryDirs,
    topN,
    libraryFamily,
  }
}

/**
 * Resolve and validate the whole deployment configuration.
 *
 * Accepts either the `profiles` shape or the legacy flat shape (which becomes one
 * profile named after its spectrum type).
 *
 * @param {object} config - the deployment configuration.
 * @returns {object} the normalized configuration.
 */
export function resolveConfig(config = {}) {
  const topN = Number.isInteger(config.topN) && config.topN > 0 ? config.topN : 10
  const warnings = []
  const rawProfiles = config.profiles

  let profiles
  let defaultProfile

  if (rawProfiles !== undefined) {
    if (rawProfiles === null || typeof rawProfiles !== 'object' || Array.isArray(rawProfiles)) {
      throw new Error('dsh-nist: profiles must be an object mapping a profile name to its settings.')
    }
    if (config.programPath !== undefined || config.workDir !== undefined
      || config.iniPath !== undefined || config.libraryDirs !== undefined) {
      throw new Error(
        'dsh-nist: profiles cannot be combined with top-level programPath/workDir/iniPath/'
        + 'libraryDirs. Put those keys inside each profile instead; two sources for the same '
        + 'paths would make the active runtime ambiguous.',
      )
    }
    if (config.spectrumType !== undefined && !SPECTRUM_TYPES.includes(config.spectrumType)) {
      throw new Error(
        `dsh-nist: spectrumType must be one of ${SPECTRUM_TYPES.join(', ')}, got '${config.spectrumType}'.`,
      )
    }

    const names = Object.keys(rawProfiles)
    if (names.length === 0) {
      throw new Error('dsh-nist: profiles must contain at least one profile.')
    }
    profiles = {}
    for (const profileName of names) {
      if (profileName.trim() === '') {
        throw new Error('dsh-nist: every profile needs a non-empty name.')
      }
      if (profileName === AUTO_PROFILE) {
        throw new Error(`dsh-nist: '${AUTO_PROFILE}' is a reserved profile name and cannot be configured.`)
      }
      profiles[profileName] = resolveProfileEntry(rawProfiles[profileName], profileName, topN)
    }

    const explicitDefault = trimmed(config.defaultProfile)
    if (explicitDefault !== undefined) {
      if (profiles[explicitDefault] === undefined) {
        throw new Error(
          `dsh-nist: defaultProfile '${explicitDefault}' is not one of the configured profiles `
          + `(${names.join(', ')}).`,
        )
      }
      defaultProfile = explicitDefault
    } else if (names.length === 1) {
      defaultProfile = names[0]
    } else if (trimmed(config.spectrumType) !== undefined) {
      const candidates = names.filter((profileName) => profiles[profileName].spectrumType === config.spectrumType)
      if (candidates.length === 1) defaultProfile = candidates[0]
    }
    if (defaultProfile === undefined) {
      throw new Error(
        'dsh-nist: defaultProfile is required when profiles has more than one entry (and cannot be '
        + 'inferred from a single matching spectrumType).',
      )
    }
  } else {
    const legacyType = trimmed(config.spectrumType) ?? 'ei'
    const profile = resolveProfileEntry({ ...config, spectrumType: legacyType }, legacyType, topN)
    profiles = { [legacyType]: profile }
    defaultProfile = legacyType
  }

  for (const profile of Object.values(profiles)) {
    if (profile.libraryFamily !== undefined && !KNOWN_LIBRARY_FAMILIES.includes(profile.libraryFamily)) {
      warnings.push(
        `profile '${profile.name}' declares libraryFamily '${profile.libraryFamily}', which auto `
        + `selection does not emit (${KNOWN_LIBRARY_FAMILIES.join(', ')}); it is only reachable by `
        + 'an explicit profile name.',
      )
    }
  }

  const active = profiles[defaultProfile]
  const searchTimeoutS = Number.isFinite(config.searchTimeoutS) && config.searchTimeoutS > 0
    ? config.searchTimeoutS
    : DEFAULT_SEARCH_TIMEOUT_S

  return {
    // Marker so the tools can tell an already-resolved config from a raw one without
    // re-validating paths (the resolved shape also carries top-level programPath, which
    // the raw-shape validator deliberately rejects when `profiles` is present).
    resolved: true,
    profiles,
    defaultProfile,
    programPath: active.programPath,
    workDir: active.workDir,
    iniPath: active.iniPath,
    libraryDirs: active.libraryDirs,
    spectrumType: active.spectrumType,
    topN: active.topN,
    searchTimeoutS,
    winIniPath: trimmed(config.winIniPath)
      ?? (process.platform === 'win32' ? join(process.env.windir ?? 'C:\\Windows', 'WIN.INI') : undefined),
    outputDir: trimmed(config.outputDir),
    graceMs: Number.isFinite(config.graceMs) ? config.graceMs : DEFAULT_GRACE_MS,
    requestTimeoutMs: Number.isFinite(config.requestTimeoutMs)
      ? config.requestTimeoutMs
      : DEFAULT_REQUEST_TIMEOUT_MS,
    autoTuneIni: config.autoTuneIni === true,
    warnings,
  }
}
