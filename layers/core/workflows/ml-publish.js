export const meta = {
  name: 'ml-publish',
  description: 'Publish the branch: tests on HEAD, a test that fails on the main branch, ml-review, then push and a PR',
  whenToUse: 'On request: publish the branch with the tests and ml-review in one run',
  phases: [
    { title: 'Scope', detail: 'the branch and the commit to publish' },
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
    test: { type: 'string', description: 'the name of that changed or new test; empty when none fails' },
    applies: { type: 'boolean', description: 'false when the branch changes only tests and documents' },
    output: { type: 'string' },
  },
  required: ['caught', 'test', 'applies', 'output'],
}
const HEAD = {
  type: 'object',
  properties: {
    branch: { type: 'string', description: 'empty when HEAD is detached' },
    commit: { type: 'string' },
    clean: { type: 'boolean' },
  },
  required: ['branch', 'commit', 'clean'],
}
const PR = {
  type: 'object',
  properties: {
    url: { type: 'string', description: 'the PR, or the page where the person opens it; empty when there is none' },
    host: { type: 'string', description: "the host of origin's address; for ssh the one `ssh -G <host>` names" },
    manual: { type: 'boolean', description: 'true when the branch is pushed and the person has to open the request' },
    body: { type: 'string', description: 'with manual: the path of the file with the PR body' },
    error: { type: 'string' },
  },
  required: ['url', 'host'],
}

phase('Scope')
// The commit tested and reviewed is the commit pushed: a later commit stops the publication.
const head = await agent('In the current git repository, return the current branch (`git branch --show-current`; empty ' +
  'when HEAD is detached), the full HEAD commit and whether the working copy is clean (`git status --porcelain` ' +
  'empty). Change nothing.', { phase: 'Scope', schema: HEAD, effort: 'low' })
if (!head) return { published: false, stop: 'the branch could not be read' }
if (!head.clean) return { published: false, stop: 'the working copy has changes: commit them first' }
if (['', 'HEAD'].includes(head.branch.trim())) {
  return { published: false, stop: 'HEAD is on no branch: publish from a working branch' }
}
if ([base, 'master', 'main'].includes(head.branch)) {
  return { published: false, stop: `HEAD is on ${head.branch}: publish from a working branch` }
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
    `run there the same commands (${tests.map(command => '`' + command + '`').join(', ')}). Say caught=true only when ` +
    'a test this branch changes or adds fails there because the change is missing, and name it in test. A failure of ' +
    'any other test, or of the environment (a missing dependency, no network), is caught=false. Remove the ' +
    'worktree afterwards; change nothing in the working copy.',
    { phase: 'Tests', label: 'tests:on-base', schema: CATCH })
  if (!caught) return { published: false, stop: 'the check on the main branch did not finish' }
  if (caught.applies && !(caught.caught && caught.test.trim())) {
    return { published: false, stop: 'no test fails on the main branch: add one that the old code fails, or give ' +
      'args.unchanged with the reason the behaviour does not change', output: caught.output }
  }
}

phase('Review')
const review = await workflow('ml-review', { base, spec: options.description })
if (!review || !review.complete) {
  return { published: false, stop: review && review.note ? `the review did not finish: ${review.note}`
    : 'the review did not finish (an agent was skipped or failed): run ml-publish again',
    findings: (review && review.findings) || [] }
}
const findings = review.findings
const blockers = findings.filter(finding => finding.priority === 'P0' || finding.priority === 'P1')
if (blockers.length && round < 2) {
  return { published: false, stop: `round ${round}: confirmed P0-P1 — fix them, commit and run ml-publish again ` +
    'with round 2', findings }
}
log(blockers.length ? `round ${round}: ${blockers.length} P0-P1 left; they go into the PR as follow-ups` : 'no P0-P1')

phase('Publish')
const followUps = findings.map(finding => `- ${finding.priority} ${finding.file}:${finding.line} ${finding.title}` +
  (finding.also || []).map(other => `; also line ${other.line}: ${other.title}`).join(''))
const pr = await agent(
  `Publish the commit ${head.commit} of the branch ${head.branch}. First check that HEAD is still ${head.commit}; if it ` +
  'is not, return an error and do nothing. Push exactly that commit ' +
  `(\`git push origin ${head.commit}:refs/heads/${head.branch}\`, no force), then set the upstream ` +
  `(\`git config branch.${head.branch}.remote origin\` and \`git config branch.${head.branch}.merge ` +
  `refs/heads/${head.branch}\`; a failure there does not stop the PR). Write the PR body to a file outside ` +
  `the repository: the text of ${options.description}` +
  (followUps.length ? ` followed by a section "## Follow-ups" with these lines:\n${followUps.join('\n')}\n` : '. ') +
  'Find the host of origin (behind an alias of ~/.ssh/config it is the hostname line of `ssh -G <alias>`; ssh.github.com ' +
  'is github.com). When it is neither github.com nor a server `gh auth status --hostname <host>` is signed in to, use no gh: ' +
  `open the merge request into ${base} with that hosting's own program if it is installed and signed in (update an open ` +
  'one), otherwise return manual=true, as url the link of the merge request page the server printed in its answer to the ' +
  'push (empty when it printed none) and as body the path of the file, and leave the file there. On GitHub: ' +
  `if the branch you pushed already has an open PR into ${base} (\`gh pr list --head ${head.branch} --base ${base} ` +
  `--state open --json number,url,headRepositoryOwner\`, with the owner of origin's push address as the head owner), ` +
  `replace its body with that file (\`gh pr edit <number> --body-file <file>\`) and return its URL; leave a PR into ` +
  `another branch as it is. Otherwise run \`gh pr create --base ${base} --head ${head.branch} --title ` +
  `${JSON.stringify(options.title)} --body-file <file>\`, with \`--head <owner>:${head.branch}\` when origin is a fork. Do not merge the PR.`,
  { phase: 'Publish', label: 'publish', schema: PR, effort: 'low' })
// Only another hosting leaves the request to the person: on GitHub a branch without its PR is not published.
const byHand = Boolean(pr && pr.manual)
const sent = Boolean(pr && !pr.error && (byHand ? pr.host.trim() && !/(^|\.)github\.com$/i.test(pr.host.trim()) : pr.url))
return { published: sent, url: pr ? pr.url : '', error: pr ? pr.error || (sent ? '' : 'no PR was opened') : 'no answer',
  ...(sent && byHand ? { next: `the branch is pushed; open the merge request by hand, its text is in ${pr.body}` } : {}),
  ...(review.note ? { note: review.note } : {}), findings }
