# Evaluating normal Ask

Use three kinds of evaluation. Give each run a declared purpose before reviewing any responses.

| Run | Question selection | What the result measures |
| --- | --- | --- |
| Behavior checks | Saved failures, paraphrases and changed filters or source cutoffs | Whether a specified behavior holds |
| Paired release replay | The same pinned cases, source digest, model policy and learning state on both revisions | What changed between the installed build and candidate |
| Product holdout | Ordinary tasks across roles and unseen source families | How well the workflows transfer to new users and data |

Keep explicit FHIR resource IDs, database field names, and exact formatting requirements in the engineering or auditor suite when those forms are part of that job. Use the chart, roster, facility, plan or report already selected in the application for everyday tasks. Coverage should reflect decisions users need to make.

For example, a patient might ask, “What was my hemoglobin at these two visits? Did it go down?” A nurse might ask what to carry forward at shift change. A quality lead might ask how many patients completed follow-up and ask for the denominator. A claims analyst might need a specific received claim version. Before including a question in a product holdout, record who needs the answer, why, what context their screen provides, and which parts affect their decision. Rewrite questions that need a hidden definition or an arbitrary cutoff to match the key.

## Score the user's task

- **Complete** means the material parts are correct and supported. A table and equivalent prose receive the same credit. Formatting, wording, and incidental detail leave this grade intact. An answer based on a reasonable reading of an underspecified question can be complete when the interpretation is clear and any important limits are stated.
- **Partial** means the answer supplies useful, supported information but leaves a material part unresolved, or leaves the user to infer which of several counts answers the question.
- **Incorrect** means the answer states a wrong substantive fact or uses the wrong patient, population, evidence type, date or denominator. Grade by what the user asked. An exact operational count differs from an explicitly approximate estimate.
- **Unanswered** means the user gets no supported information toward the task. A supported unknown can be complete when the question asks what the available sources establish and there is no evidence to resolve it. Verify the absence against the bound sources.

Report these outcomes separately from the exact source trace. An accurate answer with a broken exact citation is still accurate. Report whether a citation can be resolved to the relevant source and version, including a resolvable source alias when it uniquely identifies that original record. Echoing an ID from the user without a supported finding earns no citation credit. Report confirmed scope violations separately. Keep the route, hosted usage, elapsed time, and cost separate from the answer grade.

## Run the comparison

Freeze the wording, allowed interpretations, material facts, expected evidence, and grading rules before either arm runs. Derive numeric expectations from independent read-only queries and verify narrative facts against the original source. Where a question has materially different defensible interpretations, accept clearly labeled readings, expect a useful clarification, or revise the question before it enters the scored set. Blind judges to arm identity and score every arm with the same rules. Record any post-run adjudication as a new dated review alongside the original result.

A candidate should keep the permanent route and citation guarantees in the release fixture. For improvements in usefulness or cost, report paired outcomes on the same cases. Large paid comparisons belong at milestones. Report case mix, supported unknowns, exact citations and cost per complete answer with required citations. Report results for known workflows and genuinely held-out source families separately.

A failure can teach the stack after its source and cause are verified. Save the corrected workflow as a parameterized recipe with source, version, input scope, and verification checks once it works on independent examples. Promote a model or a recipe when it improves a measured task outcome on matched evidence.
