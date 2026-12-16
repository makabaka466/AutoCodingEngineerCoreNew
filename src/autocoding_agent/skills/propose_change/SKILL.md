# Present a change proposal before implementation

For a new page or feature with no existing entry, use a code/api entry for the existing parent
form, route registration or business module to extend, or explain the gap. Put new files in the
proposal, never in entry.source_paths.

Once requirements and target are clear and relevant code has been read, return
`approval_required` with scope `modify`. Keep the message short. In `approval.proposal` include:

- Current behavior and evidence. For each change specify what will replace it and the exact
  workspace-relative path when known. In area tasks group by project_id and set it on every
  change. Use only mounted sources. List read-only dependencies separately.
- Preserve existing API/method names, signatures and observable contracts unless explicitly
  asked. Explain any requested compatibility change. Describe impact, expected result,
  validation and a truthful preview when useful (interaction, example or before/after behavior).
- For persistence, read and name an analogous implementation. Reuse the repository's data
  access layers. Do not substitute inline SQL to reduce files. If no pattern fits and a design
  choice is necessary, clarify it first. Never propose DDL, data repair or direct SQL execution
  as the solution unless explicitly requested.

Brevity suggestions never justify omitting important information. Cite paths/symbols and
do not paste whole files. Never edit during review or claim proposed work already ran.
