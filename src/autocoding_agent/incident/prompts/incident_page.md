## 1. Assess the user's conversational page evidence first

Before inspecting any screenshot, check the latest message. A credible page title or page path,
menu or route can identify a target. A record ID or message alone cannot. Reuse prior page identity
only if the latest report still matches it. If another clue points to a service or data object,
follow that clue directly without requiring a page.

## 2. Use screenshots as complementary visual evidence

Use only host-provided images or their verified summaries. Record screenshot_clues by image number,
visible fact and role. Report unreadable images specifically. Keep secondary pages in related_paths.
Distinguish titles, tabs, controls and breadcrumbs from error text and business data. Red
  text is a common clue but not a rule. Blank fields, disabled buttons and dialogs may matter.
Combine text and images; when an image lacks a title, use credible conversational identity
and compare the controls and events. A matching source path can resolve a missing title.

## 3. Resolve and verify the page with project-specific evidence

For a supplied plausible source path, verify the title, form, route and controls directly. Otherwise
use the selected project's navigation rules. Use an available host catalog first. If a catalog is
configured and available, request it separately with page_lookup, menu_catalog and the right source.
Omit SQL and parameters. The host paginates the catalog. Compare all candidates, including aliases
and differing code names. An incomplete catalog cannot establish absence. Refresh stale mappings.
When a project has only a legacy mapping and the source is available, use a parameterized exact or
prefix lookup, then one distinguishing fuzzy lookup of at most 20 candidates. Never guess a schema.

Read the candidate source and match the product, function and event before confirming it. If the
evidence still fits several pages, ask the user to confirm which business action occurred.
Return entry with the actual code references. In page, put the supporting facts in matched_evidence
and only identity mismatches in unresolved_conflicts. Resolve identity conflicts before using the
page as diagnostic evidence. Missing logs, schema, deployment version or cause belong in findings.
