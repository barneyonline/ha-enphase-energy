// Run the actual assignment step against GitHub API doubles.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const { test } = require('node:test');

const workflow = readFileSync(resolve(__dirname, '../../.github/workflows/auto_assign.yml'), 'utf8');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const assign = new AsyncFunction('context', 'github', workflow.split('          script: |\n')[1]);

async function run(overrides = {}, linked = [{ number: 42 }], branch = 'feature/test') {
  const repo = { owner: 'barneyonline', repo: 'ha-energy-manager-for-enphase' };
  const source = { id: 2, owner: { login: 'contributor' } };
  const workflow_run = {
    head_repository: source, head_branch: branch, head_sha: 'abc', pull_requests: linked,
  };
  const pr = {
    number: 42, user: source.owner, head: { repo: source, ref: branch, sha: 'abc' },
    assignees: [], labels: [], requested_reviewers: [], ...overrides,
  };
  const calls = [];
  const github = {
    paginate: async (method, params) => {
      assert.equal(method, github.rest.pulls.list);
      assert.equal(params.head, 'contributor:' + branch);
      assert.equal(params.state, 'open');
      return [pr];
    },
    rest: {
      issues: { addAssignees: params => calls.push(params) },
      pulls: { list() {}, requestReviewers: params => calls.push(params) },
    },
  };
  await assign({ repo, payload: { workflow_run } }, github);
  return calls;
}

const owner = { login: 'barneyonline' };
const repo = { owner: owner.login, repo: 'ha-energy-manager-for-enphase' };
const assignment = { ...repo, issue_number: 42, assignees: [owner.login] };
const review = { ...repo, pull_number: 42, reviewers: [owner.login] };

test('assigns the linked PR and handles missing fork links', async () => {
  assert.deepEqual(await run(), [assignment, review]);
  assert.deepEqual(await run({}, []), [assignment, review]);
});

test('ignores unrelated PR numbers, stale commits, other branches and repositories', async () => {
  assert.deepEqual(await run({ number: 43 }), []);
  const head = { repo: { id: 2 }, ref: 'feature/test', sha: 'abc' };
  for (const change of [{ sha: 'old' }, { ref: 'other' }, { repo: { id: 3 } }, { repo: null }]) {
    assert.deepEqual(await run({ head: { ...head, ...change } }, []), []);
  }
});

test('avoids self-review, draft, managed and duplicate requests', async () => {
  for (const pr of [{ user: owner }, { draft: true }, { labels: [{ name: 'automation/hal' }] },
                    { requested_reviewers: [owner] }]) {
    assert.deepEqual(await run(pr), [assignment]);
  }
  assert.deepEqual(await run({}, [], 'codex/issue-12'), [assignment]);
  assert.deepEqual(await run({ assignees: [owner] }), [review]);
  assert.deepEqual(await run({ assignees: [owner], requested_reviewers: [owner] }), []);
});

test('the scheduled fallback covers conflicting PRs without a Tests run', async () => {
  const pr = {
    number: 42, head: { ref: 'conflict' }, user: { login: 'author' },
    assignees: [], labels: [], requested_reviewers: [],
  };
  const calls = [];
  const history = [];
  const github = {
    rest: {
      issues: { addAssignees: params => calls.push(params), listEventsForTimeline() {} },
      pulls: { list() {}, requestReviewers: params => calls.push(params) },
    },
    paginate: async (method, params) => {
      if (method === github.rest.pulls.list) {
        assert.equal(params.head, undefined);
        assert.equal(params.state, 'open');
        return [pr];
      }
      assert.equal(method, github.rest.issues.listEventsForTimeline);
      assert.equal(params.issue_number, 42);
      return history;
    },
  };
  const context = { repo, payload: {}, eventName: 'schedule' };
  await assign(context, github);
  assert.deepEqual(calls.splice(0), [assignment, review]);
  history.push({ event: 'unassigned', assignee: owner }, { event: 'reviewed', user: owner });
  await assign(context, github);
  assert.deepEqual(calls, []);
  history.pop();
  history.push({ event: 'review_request_removed', requested_reviewer: owner });
  await assign(context, github);
  assert.deepEqual(calls, []);
});
