# Implement an approved change

Use this method only in implement mode.

1. Reuse the investigation and the user's approved intent.
2. Treat the approved proposal as the modification boundary. Make the smallest coherent change that
   fully handles that exact plan.
3. Follow local conventions, reuse existing code, and preserve call contracts and unrelated user work.
4. Add comments only where they explain intent, boundaries, or non-obvious behavior.
5. Keep single-use ordinary logic inline. Extract a shared helper only for at least two actual uses
   with the same responsibility; this does not require extraction. Avoid chains of generic helper
   wrappers; normal Business/DAO layering is unaffected.
6. Self-check compatibility, clear naming, and direct flow; report exact workspace-relative changed
   files. Keep the final message a concise outcome summary with material validation results and
   remaining risks; the host appends the detailed execution audit, so do not repeat the approved
   proposal. When executable validation is warranted, request verify approval rather than claiming
   it ran.
7. A changed file does not prove a requirement is implemented. Before returning completed or
   asking for verify approval, return `implementation_review.requirements` for every approved
   `change_id`: status `pending`, `partial`, `satisfied`, `already_satisfied`, or `uncertain`.
   `satisfied`, `partial`, and `already_satisfied` require `evidence_paths` to files actually Read
   in this turn whose content matches the current file. Use `already_satisfied` only when the
   unchanged original code already meets that requirement; use `partial` with concrete `remaining`
   work when only part of the requirement is done.

If new evidence requires a material change to the approved design, additional files, or broader
impact, stop before expanding the edit and return a new `approval_required` modify proposal for the
user to review.

Do not broaden the product scope, perform cleanup unrelated to the task, or write outside the bound
workspace.
