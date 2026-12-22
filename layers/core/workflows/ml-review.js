export const meta = {
  name: 'ml-review',
  description: 'Review the branch diff: reviewers by dimension in parallel (and Codex when signed in), each finding checked by three skeptics',
  whenToUse: 'Before a PR in the native mode of ml-setup (rule NAT-4), or to review any branch against its main branch',
  phases: [
    { title: 'Scope', detail: 'the diff of the branch from its main branch' },
    { title: 'Review', detail: 'one reviewer per dimension, Codex when signed in' },
    { title: 'Verify', detail: 'three skeptics check each finding and refute it only with evidence' },
  ],
}

// args: { base?: 'main', spec?: 'path to the task spec or PR description' }
// Returns { complete, base, findings, refuted, dropped }: complete is false when any step did not finish (a skipped
// agent, an API error) — then the review proves nothing, and ml-publish stops. dropped: the findings the skeptics
// refuted, each with their reasons.
const base = (args && args.base) || 'main'
const spec = (args && args.spec) || ''

const SCOPE = {
  type: 'object',
  properties: {
    base: { type: 'string', description: 'merge-base commit of HEAD and the main branch' },
    files: { type: 'array', items: { type: 'string' } },
    summary: { type: 'string' },
  },
  required: ['base', 'files', 'summary'],
}
const FINDINGS = {
  type: 'object',
  properties: {
    findings: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          priority: { type: 'string', enum: ['P0', 'P1', 'P2', 'P3'] },
          file: { type: 'string' },
          line: { type: 'integer' },
          title: { type: 'string' },
          body: { type: 'string', description: 'the defect, when it shows, and what breaks' },
          proof: { type: 'string', description: 'a command or input that shows it, with what it printed, if run' },
        },
        required: ['priority', 'file', 'line', 'title', 'body'],
      },
    },
  },
  required: ['findings'],
}
const VERDICT = {
  type: 'object',
  properties: { refuted: { type: 'boolean' }, reason: { type: 'string' } },
  required: ['refuted', 'reason'],
}

const RULES = 'A finding is a proven, separate, fixable defect of this change that affects correctness, security, ' +
  'performance or maintainability. P0 blocks, P1 urgent, P2 normal, P3 nice to have; at most three P3. ' +
  'No praise, no style nits, no findings outside the diff. Read the code around each changed line before you claim. ' +
  'Run a command that shows the defect when you can, and put it with its output into proof.'

phase('Scope')
const scope = await agent(
  `In the git repository of the current folder, take the merge base of HEAD with origin/${base} (or ${base} when ` +
  `there is no origin/${base}). Return that commit, the files the branch changes from it, and a short summary of ` +
  'the change. Read only; change nothing.',
  { phase: 'Scope', schema: SCOPE, effort: 'low' })
if (!scope) return { complete: false, base: '', findings: [], note: 'the diff could not be taken' }
if (!scope.files.length) return { complete: true, base: scope.base, findings: [], note: `no change against ${base}` }

const context = `The change: \`git diff ${scope.base}...HEAD\` (files: ${scope.files.join(', ')}). ` +
  `Summary: ${scope.summary}` + (spec ? ` The requirements are in ${spec}; check the change against them.` : '')
const DIMENSIONS = [
  { key: 'correctness', focus: 'correctness: logic errors, edge cases, error paths, races, broken contracts with callers' },
  { key: 'security', focus: 'security: input from outside (commands, paths, data), secrets, permissions, injection' },
  { key: 'tests', focus: 'tests and requirements: behaviour the requirements ask for and the code lacks, a changed ' +
    'behaviour no test catches (a test that would pass on the old code), tests that cannot fail' },
]

phase('Review')
const reviewers = DIMENSIONS.map(d => () => agent(
  `Review a code change for ${d.focus}. ${context} ${RULES} Read only; change nothing.`,
  { phase: 'Review', label: `review:${d.key}`, schema: FINDINGS }))
reviewers.push(() => agent(
  'Another model reviews the same change, when Codex is there. Run `codex login status`; if it fails, return no ' +
  'findings. Otherwise run, with a 30 minute limit: `codex exec review --base ' + scope.base + ' -c ' +
  'model_reasoning_effort=medium -c sandbox_mode=read-only -c developer_instructions="Review the diff yourself: ' +
  'start no other reviewer and no review skill" -o <a file outside the repository>`, read that file and return ' +
  'its findings in the schema (priority as it says, P2 when it says none). Change nothing in the repository.',
  { phase: 'Review', label: 'review:codex', schema: FINDINGS, effort: 'low' }))
const answers = await parallel(reviewers)
// Every reviewer must answer; the Codex one answers with no findings when Codex is not there.
const missing = answers.filter(answer => !answer).length
const merged = answers.filter(Boolean).flatMap(result => result.findings)
log(`${merged.length} findings from ${reviewers.length - missing} of ${reviewers.length} reviewers`)

phase('Verify')
const verified = await pipeline(merged, finding => parallel([0, 1, 2].map(index => () => agent(
  `Skeptic ${index + 1} of 3. Check this review finding about a code change: refute it only when you show it is ` +
  `wrong, not in the change, not reachable, or not a defect. ${context}\nFinding: ${finding.priority} ${finding.file}:${finding.line} ` +
  `— ${finding.title}. ${finding.body}` + (finding.proof ? `\nProof given: ${finding.proof}` : '') +
  '\nRead the code and run what you need. Answer refuted=true only with evidence against it: the code that rules ' +
  'it out or a run where it does not happen, named in reason. When it holds, or you cannot settle it either way, ' +
  'answer refuted=false. Change nothing.',
  { phase: 'Verify', label: `verify:${finding.file}:${finding.line}`, schema: VERDICT })))
  .then(votes => {
    const cast = votes.filter(Boolean)
    // Fewer than two votes decide nothing: the finding stays, marked unverified.
    return { ...finding, upheld: cast.length < 2 || cast.filter(vote => !vote.refuted).length >= 2,
      unverified: cast.length < 2, votesMissing: cast.length < 3, reasons: cast.map(vote => vote.reason) }
  }))

const findings = verified.filter(Boolean).filter(finding => finding.upheld)
  .sort((left, right) => left.priority.localeCompare(right.priority))
  .map(({ upheld, votesMissing, reasons, ...finding }) => finding)
const dropped = verified.filter(Boolean).filter(finding => !finding.upheld)
  .map(({ upheld, votesMissing, unverified, ...finding }) => finding)
log(`${findings.length} of ${merged.length} findings upheld`)
// A skeptic that did not answer leaves its finding undecided: the review is not complete.
const complete = missing === 0 && verified.filter(Boolean).length === merged.length
  && verified.filter(Boolean).every(finding => !finding.votesMissing)
return { complete, base: scope.base, findings, refuted: merged.length - findings.length, dropped }
