export const meta = {
  name: 'ml-publish',
  description: 'Publish the branch: tests on HEAD, a test that fails on the main branch, ml-review, then push and a PR',
  whenToUse: 'Before git push and gh pr create in the native mode of ml-setup (rule NAT-4)',
  phases: [
    { title: 'Tests', detail: 'the suites on HEAD, the changed tests on the main branch' },
    { title: 'Review', detail: 'the ml-review workflow' },
    { title: 'Publish', detail: 'push of the working branch and a PR, no merge' },
  ],
}

// args: { base?: 'main', tests: ['<command>', ...], title: '<PR title>', description: '<file>', round?: 1 | 2,
//         unchanged?: '<why the behaviour does not change>' }
const options = args || {}
const base = options.base || 'main'
const tests = options.tests || []
const round = options.round || 1
if (!tests.length || !options.title || !options.description) {
  return { published: false, stop: 'ml-publish needs args: tests (commands), title and description (a file)' }
}

const RUN = {
  type: 'object',
  properties: {
    passed: { type: 'boolean' },
    output: { type: 'string', description: 'the last lines of the output' },
  },
  required: ['passed', 'output'],
}
const CATCH = {
  type: 'object',
  properties: {
    caught: { type: 'boolean', description: 'some changed or new test fails on the code of the main branch' },
    applies: { type: 'boolean', description: 'false when the branch changes only tests and documents' },
    output: { type: 'string' },
  },
  required: ['caught', 'applies', 'output'],
}
const PR = {
  type: 'object',
  properties: { url: { type: 'string' }, error: { type: 'string' } },
  required: ['url'],
}

phase('Tests')
const runs = await parallel(tests.map(command => () => agent(
  `In the current git repository, with a clean working copy, run the test command \`${command}\` and report whether ` +
  'it passed, with the last lines of its output. Change no file.',
  { phase: 'Tests', label: `tests:${command.slice(0, 40)}`, schema: RUN, effort: 'low' })))
const failed = runs.map((run, index) => ({ run, command: tests[index] })).filter(item => !item.run || !item.run.passed)
if (failed.length) {
  return { published: false, stop: 'tests fail on HEAD', failed: failed.map(item => ({
    command: item.command, output: item.run ? item.run.output : 'the run did not finish' })) }
}

if (!options.unchanged) {
  const caught = await agent(
    `Check that the tests of this branch catch its change. Take the merge base of HEAD with origin/${base} (or ` +
    `${base}). If the branch changes only tests and documents, say applies=false. Otherwise make a temporary git ` +
    'worktree at that merge base outside the repository, copy into it the test files the branch changes or adds, ' +
    `run there the same commands (${tests.map(command => '`' + command + '`').join(', ')}) and say whether some test ` +
    'fails there (caught=true). Remove the worktree afterwards; change nothing in the working copy.',
    { phase: 'Tests', label: 'tests:on-base', schema: CATCH })
  if (!caught) return { published: false, stop: 'the check on the main branch did not finish' }
  if (caught.applies && !caught.caught) {
    return { published: false, stop: 'no test fails on the main branch: add one that the old code fails, or give ' +
      'args.unchanged with the reason the behaviour does not change', output: caught.output }
  }
}

phase('Review')
const review = await workflow('ml-review', { base, spec: options.description })
const findings = (review && review.findings) || []
const blockers = findings.filter(finding => finding.priority === 'P0' || finding.priority === 'P1')
if (blockers.length && round < 2) {
  return { published: false, stop: `round ${round}: confirmed P0-P1 — fix them, commit and run ml-publish again ` +
    'with round 2', findings }
}
log(blockers.length ? `round ${round}: ${blockers.length} P0-P1 left; they go into the PR as follow-ups` : 'no P0-P1')

phase('Publish')
const followUps = findings.map(finding => `- ${finding.priority} ${finding.file}:${finding.line} ${finding.title}`)
const pr = await agent(
  `Publish the current branch. It must not be ${base} or master; if it is, return an error and do nothing. Push it ` +
  '(`git push -u origin HEAD`, no force). If a PR for this branch is open, the push updates it: return its URL. ' +
  `Otherwise run \`gh pr create --base ${base} --title <title> --body-file <file>\` with the title ` +
  `${JSON.stringify(options.title)} and a body made of the file ${options.description}` +
  (followUps.length ? ` followed by a section "## Follow-ups" with these lines:\n${followUps.join('\n')}\n` : '. ') +
  'Do not merge the PR.',
  { phase: 'Publish', label: 'publish', schema: PR, effort: 'low' })
return { published: Boolean(pr && pr.url && !pr.error), url: pr ? pr.url : '', error: pr ? pr.error || '' : 'no answer',
  findings }
