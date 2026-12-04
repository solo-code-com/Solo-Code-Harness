// Skill router - the in-process port of tools/skill_router.py.
//
// A hook that spawned Python measured 80.8-96.6 ms here (a bare interpreter is
// 35.9-38.4 ms) and the whole context hook has to fit in under 50 ms, so the
// scoring runs here instead. The reference stays tools/skill_router.py: edit
// this file and that one together, because tools/test_skill_router_parity.py
// runs both over the same prompts and fails when the hints drift by a byte.
//
// Dependency-free on purpose: node:fs and node:path only, no npm module.

import { readFileSync } from "node:fs"
import { join } from "node:path"

const K1 = 1.5
const B = 0.75
const ID_BONUS = 5.0

const TOP1_MIN_SCORE = 2.0
const TOP3_MIN_SCORE = 1.0
const TOP1_MIN_MARGIN = 0.25

const HINT_TOKEN_LIMIT = 300
const CHARS_PER_TOKEN = 3.6
const HINT_DESCRIPTION_CHARS = 120

// route()'s own default; the hint names at most this many skills.
const TOP = 3

// Mirrors STOPWORDS in tools/skill_index.py verbatim; tools/test_skill_router_parity.py
// fails if the two sets drift.
const STOPWORDS = new Set([
  "about",
  "across",
  "add",
  "added",
  "adding",
  "adds",
  "after",
  "again",
  "against",
  "all",
  "also",
  "an",
  "and",
  "another",
  "any",
  "anything",
  "are",
  "around",
  "as",
  "at",
  "be",
  "before",
  "being",
  "both",
  "but",
  "by",
  "can",
  "could",
  "do",
  "does",
  "doesn",
  "don",
  "each",
  "either",
  "else",
  "even",
  "every",
  "exist",
  "exists",
  "for",
  "from",
  "get",
  "gets",
  "give",
  "gives",
  "has",
  "have",
  "here",
  "how",
  "if",
  "in",
  "into",
  "is",
  "it",
  "its",
  "just",
  "like",
  "make",
  "makes",
  "making",
  "many",
  "may",
  "me",
  "might",
  "more",
  "most",
  "much",
  "my",
  "need",
  "needs",
  "no",
  "not",
  "now",
  "of",
  "off",
  "often",
  "on",
  "one",
  "only",
  "or",
  "other",
  "our",
  "out",
  "over",
  "own",
  "same",
  "see",
  "should",
  "since",
  "so",
  "something",
  "still",
  "such",
  "take",
  "takes",
  "than",
  "that",
  "the",
  "their",
  "them",
  "then",
  "there",
  "these",
  "they",
  "this",
  "those",
  "to",
  "under",
  "until",
  "up",
  "upon",
  "us",
  "use",
  "used",
  "uses",
  "using",
  "very",
  "want",
  "wants",
  "was",
  "we",
  "well",
  "were",
  "what",
  "when",
  "where",
  "whether",
  "which",
  "while",
  "who",
  "why",
  "will",
  "with",
  "without",
  "would",
  "you",
  "your",
])

// tools/skill_index.py's TOKEN_SPLIT. The range keeps Vietnamese diacritics
// (U+00C0..U+1EF9) rather than folding them away; the split runs after the
// lowercase, exactly as there.
const TOKEN_SPLIT = /[^0-9a-z\u00c0-\u1ef9]+/

const MIN_TOKEN_LENGTH = 2

// Tokenise text the way skill_index.keywords_from does: stopwords removed, a
// two-character floor, no stemming.
export function tokenize(text) {
  return String(text ?? "")
    .toLowerCase()
    .split(TOKEN_SPLIT)
    .filter((token) => token.length >= MIN_TOKEN_LENGTH && !STOPWORDS.has(token))
}

// Python measures length in code points, not UTF-16 units, so hints containing
// an ellipsis or a description with a non-BMP character cut at the same place.
function codePointLength(text) {
  return Array.from(String(text)).length
}

function truncate(text, limit) {
  const collapsed = String(text).replace(/\s+/g, " ").trim()
  const chars = Array.from(collapsed)
  if (chars.length <= limit) return collapsed
  return chars.slice(0, limit - 1).join("").trimEnd() + "\u2026"
}

function estimateTokens(text) {
  return codePointLength(text) / CHARS_PER_TOKEN
}

function fitHint(lines) {
  const text = lines.join("\n")
  if (estimateTokens(text) <= HINT_TOKEN_LIMIT) return text
  const kept = []
  for (const line of lines) {
    if (estimateTokens([...kept, line].join("\n")) > HINT_TOKEN_LIMIT) break
    kept.push(line)
  }
  return kept.length > 0 ? kept.join("\n") : truncate(text, Math.trunc(HINT_TOKEN_LIMIT * CHARS_PER_TOKEN))
}

function describe(skill) {
  const raw = skill?.description ? String(skill.description) : ""
  const description = truncate(raw, HINT_DESCRIPTION_CHARS)
  if (!description) return `\`${skill?.id}\``
  return `\`${skill?.id}\` \u2014 ${description}`
}

function hintForRanking(ranked, ids) {
  const byId = new Map(ranked.map((entry) => [entry.id, entry.skill]))
  if (ids.length === 1) return fitHint([`Skill hint: load ${describe(byId.get(ids[0]))}`])
  const lines = ["Skill hints (best first):"]
  for (const id of ids) lines.push(`- ${describe(byId.get(id))}`)
  return fitHint(lines)
}

function hintForNone(ranked) {
  const lines = ["Skill hint: no skill matched this prompt strongly."]
  const closest = ranked
    .filter((entry) => entry.score > 0)
    .slice(0, 5)
    .map((entry) => entry.id)
  if (closest.length > 0) lines.push("Closest: " + closest.map((id) => `${id} (weak)`).join(", "))
  const sample = ranked.map((entry) => entry.id).sort().slice(0, 3)
  if (sample.length > 0) lines.push("Or ask for a skill by name: " + sample.join(", "))
  return fitHint(lines)
}

function documentTerms(skill) {
  const keywords = Array.isArray(skill?.keywords) ? tokenize(skill.keywords.join(" ")) : []
  return typeof skill?.description === "string" ? keywords.concat(tokenize(skill.description)) : keywords
}

function bm25(documents, query) {
  const total = documents.length
  if (total === 0) return []
  const lengths = documents.map((document) => document.length)
  const sum = lengths.reduce((accumulator, length) => accumulator + length, 0)
  const avgdl = sum ? sum / total : 0.0

  const documentFrequency = new Map()
  for (const document of documents) {
    for (const term of new Set(document)) {
      documentFrequency.set(term, (documentFrequency.get(term) ?? 0) + 1)
    }
  }

  const scores = new Array(total).fill(0.0)
  for (const term of new Set(query)) {
    const frequency = documentFrequency.get(term) ?? 0
    if (frequency === 0) continue
    const idf = Math.log(1 + (total - frequency + 0.5) / (frequency + 0.5))
    for (let index = 0; index < documents.length; index += 1) {
      const tf = documents[index].filter((token) => token === term).length
      if (tf === 0) continue
      const norm = avgdl ? K1 * (1 - B + (B * lengths[index]) / avgdl) : K1
      scores[index] += (idf * (tf * (K1 + 1))) / (tf + norm)
    }
  }
  return scores
}

// True when the skill id appears as a word, not inside a longer word.
function idInPrompt(skillId, promptLower) {
  const escaped = skillId.toLowerCase().replace(/[.*+?^${}()|[\]\\]/g, "\\$&")
  return new RegExp(`(?<![0-9a-z-])${escaped}(?![0-9a-z-])`).test(promptLower)
}

// The ranking route() builds: scored, id-bonused, best first, ties by id.
// null means "no usable index"; [] means "an index with nothing usable in it".
function rank(index, prompt) {
  const entries = index && typeof index === "object" ? index.skills : undefined
  if (!Array.isArray(entries) || entries.length === 0) return null
  const skills = entries.filter((entry) => entry && typeof entry === "object" && entry.id)
  if (skills.length === 0) return []

  const scores = bm25(skills.map(documentTerms), tokenize(prompt))
  const promptLower = String(prompt ?? "").toLowerCase()
  const ranked = skills.map((skill, position) => ({ id: String(skill.id), skill, score: scores[position] }))
  for (const entry of ranked) {
    if (idInPrompt(entry.id, promptLower)) entry.score += ID_BONUS
  }
  ranked.sort((left, right) => {
    if (left.score !== right.score) return right.score - left.score
    return left.id < right.id ? -1 : left.id > right.id ? 1 : 0
  })
  return ranked
}

// Score every skill in `index` against `prompt`, best first.
export function scoreAll(index, prompt) {
  return rank(index, prompt) ?? []
}

// Map a ranking to the decision, plus the ids the hint would name.
export function decide(entries) {
  const ranked = Array.isArray(entries) ? entries : []
  const s1 = ranked.length > 0 ? ranked[0].score : 0.0
  const s2 = ranked.length > 1 ? ranked[1].score : 0.0
  const margin = s1 > 0 ? (s1 - s2) / s1 : 0.0
  const positive = ranked.filter((entry) => entry.score > 0).slice(0, TOP)

  if (s1 >= TOP1_MIN_SCORE && margin >= TOP1_MIN_MARGIN) {
    return { mode: "top1", chosen: positive.length > 0 ? [positive[0].id] : [] }
  }
  if (s1 >= TOP3_MIN_SCORE) {
    return { mode: "top3", chosen: positive.map((entry) => entry.id) }
  }
  return { mode: "none", chosen: [] }
}

// The exact string route()["hint"] returns for the same index and prompt.
export function hintFor(index, prompt) {
  const ranked = rank(index, prompt)
  if (ranked === null) return "Skill hint: no skill index is available, so no skill matched."
  if (ranked.length === 0) return "Skill hint: no skill matched this prompt."
  const { mode, chosen } = decide(ranked)
  if (mode === "none" || chosen.length === 0) return hintForNone(ranked)
  return hintForRanking(ranked, chosen)
}

// <directory>/.kilo/skill-index.json, or null when it is missing, unreadable,
// not JSON, or not schema 1. Never throws: a broken index must not break a turn.
export function loadIndex(directory) {
  try {
    const raw = readFileSync(join(String(directory ?? "."), ".kilo", "skill-index.json"), "utf8")
    const data = JSON.parse(raw)
    if (!data || typeof data !== "object" || data.schema !== 1) return null
    const skills = data.skills
    if (!Array.isArray(skills)) return null
    if (!skills.every((entry) => entry && typeof entry === "object" && !Array.isArray(entry))) return null
    return data
  } catch {
    return null
  }
}
