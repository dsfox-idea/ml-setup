export const meta = {
  name: 'ml-review',
  description: 'Review the branch diff: reviewers by dimension in parallel{{#other_vendor_review}} (and Codex when signed in){{/other_vendor_review}}, each finding checked by three skeptics',
  whenToUse: 'On request: review a branch against its main branch',
  phases: [
    { title: 'Scope', detail: 'the diff of the branch from its main branch' },
    { title: 'Review', detail: 'one reviewer per dimension{{#other_vendor_review}}, Codex when signed in{{/other_vendor_review}}' },
    { title: 'Merge', detail: 'the same defect from several reviewers becomes one finding' },
    { title: 'Verify', detail: 'three skeptics check each finding and refute it only with evidence' },
  ],
}

// args: { base?: 'main', spec?: 'path to the task spec or PR description' }
// Returns { complete, base, findings, refuted, dropped }: complete is false when any step did not finish (a skipped
// agent, an API error) or HEAD has no common base with the main branch — then the review proves nothing, and ml-publish
// stops with the note. dropped: the findings the skeptics refuted, each with their reasons. A finding several reviewers
// reported has the others' lines and titles in also.
const base = (args && args.base) || 'main'
const spec = (args && args.spec) || ''

const SCOPE = {
  type: 'object',
  properties: {
    base: { type: 'string', description: 'merge-base commit of HEAD and the main branch; empty when there is none' },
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
// {{#other_vendor_review}}Codex can fail where the agent that runs it does not: an empty list would pass for a clean review.
const CODEX_FINDINGS = {
  ...FINDINGS,
  properties: {
    ...FINDINGS.properties,
    absent: { type: 'string', description: 'why Codex cannot review now: not installed, not signed in, out of its limit' },
    failed: { type: 'string', description: 'any other reason why there is no whole review' },
  },
}
// {{/other_vendor_review}}
const GROUPS = {
  type: 'object',
  properties: {
    groups: {
      type: 'array',
      description: 'one list of finding numbers per defect reported more than once; empty when there is none',
      items: { type: 'array', items: { type: 'integer' } },
    },
  },
  required: ['groups'],
}
const VERDICT = {
  type: 'object',
  properties: { refuted: { type: 'boolean' }, reason: { type: 'string' } },
  required: ['refuted', 'reason'],
}
const VERDICTS = {
  type: 'object',
  properties: { refuted: { type: 'array', items: { type: 'integer' } }, reason: { type: 'string' } },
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
  'the change. When neither branch exists or git finds no merge base (a shallow clone), return an empty base and say ' +
  'why in the summary; take no other commit instead. Read only; change nothing.',
  { phase: 'Scope', schema: SCOPE, effort: 'low' })
const nothing = { findings: [], refuted: 0, dropped: [] }
if (!scope) return { complete: false, base: '', ...nothing, note: 'the diff could not be taken' }
if (!scope.base.trim()) {
  return { complete: false, base: '', ...nothing, note: `HEAD has no common base with ${base}: ${scope.summary}` }
}
if (!scope.files.length) return { complete: true, base: scope.base, ...nothing, note: `no change against ${base}` }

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
// {{#other_vendor_review}}The setup leaves this out where the person let no other vendor review their code.
reviewers.push(() => agent(
  'Another model reviews the same change, when Codex is there. Run this command, which may take 30 minutes: ' +
  // The setup writes the paths of this machine into the line, with quotes when they need them.
  `python3 ~/.claude/hooks/codex_review.py --base ${scope.base} -o <a file outside the repository>` +
  ' . When it ends with 0, read the file and return its findings in the schema (priority as it says, P2 when it says ' +
  'none). When it says that Codex is not installed, not signed in or out of its limit, return no findings and that in ' +
  'absent: the other reviewers do without it. After any other end return the findings it printed and its reason in ' +
  'failed. After a whole review leave both out. Change nothing in the repository.',
  { phase: 'Review', label: 'review:codex', schema: CODEX_FINDINGS, effort: 'low' }))
// {{/other_vendor_review}}
const answers = await parallel(reviewers)
// Every reviewer must answer; the Codex one answers with no findings when Codex is not there.
const missing = answers.filter(answer => !answer || answer.failed).length
const note = answers.filter(Boolean).map(({ absent, failed }) => failed || absent).filter(Boolean)
  .map(reason => `no whole review by Codex: ${reason}`).join('; ')
if (note) log(note)
// One name for a file however the reviewer wrote it: ./a.py and /home/x/repo/a.py are a.py of the scope.
const named = file => {
  const plain = file.replace(/\\/g, '/').replace(/^\.\//, '')
  if (!/^(\/|[A-Za-z]:\/)/.test(plain)) return plain  // src/a.py is another file than a.py
  return scope.files.filter(known => plain.endsWith('/' + known)).sort((a, b) => b.length - a.length)[0] || plain
}
const found = answers.flatMap((answer, reviewer) => answer
  ? answer.findings.map(finding => ({ ...finding, file: named(finding.file), reviewer })) : [])
log(`${found.length} findings from ${reviewers.length - missing} of ${reviewers.length} reviewers`)

phase('Merge')
// Near lines or like words do not make two findings one, so an agent says which are the same. A wrong answer must not
// lose a finding: only findings of different reviewers in one file are joined, the skeptics judge each of the joined
// reports, and without an answer all findings stay apart.
const shared = found.filter(one => found.some(other => other.file === one.file && other.reviewer !== one.reviewer))
const same = shared.length ? await agent(
  'Several reviewers read the same code change. Find the findings below that report one and the same defect: the same ' +
  'cause in the same place, so that one fix closes them all. Different defects on the same or neighbouring lines are ' +
  'not the same; when in doubt, leave them apart. Return the groups of their numbers. Change nothing.\n' +
  shared.map((finding, number) => `${number}. reviewer ${finding.reviewer + 1}, ${finding.file}:${finding.line} — ` +
    `${finding.title}. ${finding.body}`).join('\n'),
  { phase: 'Merge', schema: GROUPS, effort: 'low' }).catch(() => null) : null
const joined = new Set()
const merged = []  // lists of reports: one report, or several of the same defect
for (const numbers of same ? same.groups : []) {
  const group = numbers.map(number => shared[number])
  if (group.length < 2 || group.some(report => !report || joined.has(report) || report.file !== group[0].file) ||
      new Set(group.map(report => report.reviewer)).size < group.length) continue
  group.forEach(report => joined.add(report))
  merged.push(group)
}
merged.push(...found.filter(finding => !joined.has(finding)).map(finding => [finding]))
if (joined.size) log(`${merged.length} findings after joining the same defects`)

phase('Verify')
const described = report => `${report.priority} ${report.file}:${report.line} — ${report.title}. ${report.body}` +
  (report.proof ? `\nProof given: ${report.proof}` : '')
const verified = await pipeline(merged, reports => parallel([0, 1, 2].map(index => () => agent(
  `Skeptic ${index + 1} of 3. Check this review finding about a code change: refute it only when you show it is ` +
  `wrong, not in the change, not reachable, or not a defect. ${context}\nFinding: ` +
  (reports.length === 1 ? described(reports[0]) : 'several reviewers reported it; judge each report by itself.\n' +
    reports.map((report, number) => `Report ${number + 1}: ${described(report)}`).join('\n')) +
  '\nRead the code and run what you need. Answer refuted=true only with evidence against it: the code that rules ' +
  'it out or a run where it does not happen, named in reason. When it holds, or you cannot settle it either way, ' +
  'answer refuted=false. Change nothing.' +
  (reports.length === 1 ? '' : ' Here refuted is the list of the numbers of the reports you refute, empty for none.'),
  { phase: 'Verify', label: `verify:${reports[0].file}:${reports[0].line}`,
    schema: reports.length === 1 ? VERDICT : VERDICTS })))
  .then(votes => {
    const cast = votes.filter(Boolean)
    const against = number => cast.filter(vote => reports.length === 1 ? vote.refuted : vote.refuted.includes(number + 1)).length
    // Fewer than two votes decide nothing: the finding stays, marked unverified.
    const holds = number => cast.length < 2 || cast.length - against(number) >= 2
    return { upheld: reports.filter((_, number) => holds(number)), refuted: reports.filter((_, number) => !holds(number)),
      unverified: cast.length < 2, votesMissing: cast.length < 3, reasons: cast.map(vote => vote.reason) }
  }))

// A finding of several reports is the most urgent of those that held, with what the others say; a refuted one is not
// part of it.
const findings = verified.filter(Boolean).filter(result => result.upheld.length).map(({ upheld, unverified }) => {
  const [{ reviewer, ...first }, ...others] = [...upheld].sort((left, right) => left.priority.localeCompare(right.priority))
  const also = others.map(({ line, title }) => ({ line, title }))
  const proof = [first, ...others].map(report => report.proof).filter(Boolean).join('\n')
  return { ...first, ...(proof ? { proof } : {}), ...(also.length ? { also } : {}), unverified, body: [first.body, ...others.map(report =>
    `Also reported at line ${report.line}: ${report.title}. ${report.body}`)].join('\n') }
}).sort((left, right) => left.priority.localeCompare(right.priority))
const dropped = verified.filter(Boolean).flatMap(({ refuted, reasons }) =>
  refuted.map(({ reviewer, ...report }) => ({ ...report, reasons })))
log(`${findings.length} of ${merged.length} findings upheld`)
// A skeptic that did not answer leaves its finding undecided: the review is not complete.
const complete = missing === 0 && verified.filter(Boolean).length === merged.length
  && verified.filter(Boolean).every(finding => !finding.votesMissing)
return { complete, base: scope.base, findings, refuted: dropped.length, dropped, ...(note ? { note } : {}) }
