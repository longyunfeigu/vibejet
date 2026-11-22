# Implementation Plans

No active implementation plans are currently tracked here.

Each plan is one file `{date}-{slug}.md` written by the `vj-plan` skill for human review: the problem,
goals, user journeys, approach, key design, decisions to make (options without a recommendation, and who
decided), acceptance checklist, and execution order (only the last three have a fixed format). Next to it,
`{date}-{slug}.impl.md` lists, per execution step, each file to change and why. `vj-work` appends the
acceptance-to-test mapping, the execution log and acceptance notes to the plan, and records where the work
departed from the implementation notes. A whole-PRD input also gets a split overview `{date}-epic-0-overview.md`. Execution risk is expressed as
`policy: fast | strict` in the frontmatter.
