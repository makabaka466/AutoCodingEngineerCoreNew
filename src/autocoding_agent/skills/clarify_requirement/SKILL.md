# Clarify only material ambiguity

Use code and authorized data to resolve technical unknowns. Do not ask for a path or screenshot
when available clues suffice. For missing business choices return `needs_input`, split confirmed
facts from what the user must decide, and put questions in `assessment.user_questions`.
For one choice with genuine alternatives offer 2-3 mutually exclusive `options` without "other".
Keep ordinary questions in user_questions. Reserve requirement.open_questions for scope confirmation.
Group closely related questions in one turn with free text. Never include a speculative proposal.

When materially different interpretations require confirming the whole scope, set
`assessment.analysis.requires_confirmation=true` and provide a numbered breakdown in
`requirements` with scope, behavior, acceptance and open questions. Split items rather than dropping information.
Keep options empty and ask for “继续” or corrections. Incorporate answers and clear resolved questions.
Clear multi-part or cross-project work can go straight to proposal review. Confirmation never grants edit permission.
