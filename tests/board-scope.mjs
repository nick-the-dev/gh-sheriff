// Run from a temporary package directory as described in RELEASING.md.
import { readFileSync } from 'node:fs'
import { strictEqual } from 'node:assert'
import { parse } from 'yaml'
import { Parser, Lexer, Evaluator, data } from '@actions/expressions'

const { state, board } = parse(readFileSync(process.argv[2], 'utf8')).jobs
const events = [
  ['issues', {}, 'issue'],
  ['workflow_run', {}, 'changes'],
  ['schedule', {}, 'all'],
  ['workflow_dispatch', { review: false }, 'all'],
  ['workflow_dispatch', { after_run: '42' }, 'changes'],
  ['workflow_dispatch', { pr: '10' }, 'changes'],
  ['workflow_dispatch', { pr: '10', review: true }, 'changes'],
  ['workflow_dispatch', { review: true }, 'changes'],
  ['workflow_dispatch', { plan_issue: '123' }, 'skip'],
  ['issue_comment', {}, 'skip'],
]

function evaluate(source, context) {
  const tokens = new Lexer(source.trim().replace(/^\$\{\{|\}\}$/g, '')).lex().tokens
  const expr = new Parser(tokens, Object.keys(context), []).parse()
  return new Evaluator(expr, JSON.parse(JSON.stringify(context), data.reviver)).evaluate().coerceString()
}

let cases = 0
for (const [event, inputs, scope] of events) {
  for (const changed of ['', '124 125']) {
    for (const [type, branch] of [['Organization', 'main'], ['User', 'main'], ['Organization', 'other']]) {
      const github = {
        event_name: event,
        ref: 'refs/heads/' + branch,
        event: {
          issue: { number: 123 }, action: 'opened', workflow_run: { name: 'Sheriff Relay' },
          repository: { owner: { type }, default_branch: 'main' },
        },
      }
      const outputs = {}
      const ctx = {
        github, inputs, vars: { SHERIFF_WORK_STATE: 'on' },
        steps: { state: { outputs: { changed } } }, needs: { state: { outputs } },
      }
      for (const [key, expression] of Object.entries(state.outputs)) outputs[key] = evaluate(expression, ctx)
      const run = evaluate(state.if, ctx) === 'true' && evaluate(board.if, ctx) === 'true'
      const actual = run ? evaluate(board.steps[0].with.issues, ctx).trim() || 'all' : 'skip'
      let expected = scope
      if (scope === 'issue') expected = ('123 ' + changed).trim()
      if (scope === 'changes') expected = changed || 'skip'
      if (type !== 'Organization' || branch !== 'main') expected = 'skip'
      strictEqual(actual, expected, JSON.stringify({ event, inputs, changed, type, branch, expected, actual }))
      cases++
    }
  }
}
console.log(cases, 'board scope cases passed')
