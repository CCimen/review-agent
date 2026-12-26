# Review Agent console

The console uses the accepted Astryx Neutral design in light and dark modes.
The [interactive preview](preview/README.md) is the visual reference. The upstream
`@astryxdesign/theme-neutral` package owns colors, typography, spacing, and
component appearance. Figtree is served locally; code uses the theme's system monospace
stack. The separate API reference retains its bundled IBM Plex assets.

`src/layout/ConsoleLayout.tsx` uses Astryx AppShell and SideNav for the collapsible rail and
mobile drawer. Page content starts beside the rail and stops growing at 1440 CSS
pixels. The page scrolls normally so route scroll restoration and review anchors
retain their existing behavior. Search, team context, account access, and build
status stay available from the shell. Keep focused controls and anchor targets
below the mobile header.

Use `xds` MCP to inspect components, templates, and best practices before adding
new UI. The Login Card and Settings Form templates supply the login and settings
layouts. The Side Nav template uses the same shell structure. The incident console
and table templates provide useful scanning patterns for operational lists.
Adapt those patterns to actual data and actions. The login card includes optional
organization sign-in and registration. Email registration verifies an allowed
address before asking the user to choose a password.

Use Astryx controls, tables, typography, feedback, and public layout props across
the console. `src/theme.css` is the shared import entry: reset first, then Core,
Neutral, and locally served fonts. Keep that order so the reset cannot override
component styles. Do not add a separate visual stylesheet or copied theme.
The page Section has zero container padding; its VStack owns page spacing so
nested tables and sections cannot inherit an unrelated inset and overlap nearby
content. Compare pull requests and retained review requests in native tables.
Group related status and capacity details with MetadataList and explicit gaps.
Ordinary actions record their operation automatically. Only audit-log access asks
for a written justification. Owners manage SMTP in Settings; its password is
write-only and the test action uses the owner’s account email.

Keep form submission and browser validation native. Astryx text inputs forward
standard DOM attributes through a spread checked against React's input types,
which preserves required fields, autocomplete, datalists, and length limits.
Text areas use Astryx's length limit with UTF-16 clamping to match the API contract.
Numeric controls use integer validation where required; the shared Form blocks
submission of invalid drafts so a previously valid value cannot be submitted.
Published Markdown is sanitized before Astryx renders its typography, code blocks,
tables, and disclosures. Rejected URLs render as noninteractive text.

Published review text is the primary content on the reader page: on wide screens
it takes three fifths of the width and the request history is the rail beside
it, wide enough for the retained requests table to be read rather than
scrolled, and stacking below on narrow screens. A region that holds a table is
told it may shrink, so the table scrolls inside its own region instead of
pushing the page past the screen. The Result block leads with the
outcome (status dot, label, qualifier), groups commit, duration and comparison in a
MetadataList, and states a failure or coverage gap as a Banner whose title is the
next step. Request history
belongs in the secondary rail; review actions open from the selected request status.
Recovery actions remain under an advanced disclosure, with confirmation before a
change. Settings and user management share persistent navigation. Finding decisions link
to an exact published occurrence. Historical results, live worker state, container
state, and provider authentication must retain their distinct meanings.

All displayed metrics come from typed API responses. Show an unavailable or empty
state when a capability has no source. Keep provider credentials and deployment integration
logic on the server. Newly issued application credentials are shown once and
kept out of shared caches and browser storage. Build the generated API contract with the backend when
changing a public boundary.

Administration's Usage page is restricted to owners and admins. One report
supplies the active grouping, totals, ranking and token reporting coverage.
Show coverage for job attempts and registered model starts separately. A job
can stop before it reaches the model. A missing token count stays unknown.
Refresh updates that report on demand.
Users can group by team, repository or GitHub login. The server ranks and
paginates the results. Percentages use the total across all matching groups.
Show the selected metric as a horizontal share next to the desktop figures.
Keep the numbers readable without the bars. Put the counting rules below the
ranking. Separate manual starts from automatic events with a recorded sender.
Use UTC days for activity and offer exact daily counts alongside the chart.

Use rolling periods or select whole UTC dates in Usage. The last selected date
is included. An exact link can also start or end partway through a day.
Keep its original instants until the reader changes the reporting period.
Requests count by start time. Their outcomes and recorded attempts can change
later. In Teams, compare current ownership with the team recorded when each
request was accepted. Missing team records stay unknown. Both views filter
repositories by their current owner. Historical rows are aggregates and never
link to a team’s present repositories. Statistics measures publications and
tokens at event time.

The URL carries the team, reporting period and review purpose. Reset in Usage
clears the filters and returns to 30 days within the current team. Opening a
repository preserves the requester and sort. A link from Usage to Pull requests
uses the actual report boundaries. When a requester is selected, the link makes
clear that Pull requests includes all requesters.
Open a login's request log using the exact report period. Follow up only on
current explicit grants, checked from the later of grant time and period start.
Keep the team, purpose, repository and login across detailed pages. An unmatched
grant cannot establish that a person never used the service.

Activity and Pull requests share state, PR number and repository filters.
Those filters affect the list, while the top figures describe the team and
purpose. Paging moves focus to the results. Keep wide comparison tables on
desktop. With less room use Astryx List for activity, usage and service starts.
Combine related information in a single column for pull requests, repositories,
teams and membership. Account for text size and the available panel width as
the navigation rail changes.

Keep bounded page content aligned with the start of the console body on wide
screens. Operational settings pair section descriptions with one column of controls,
stacking on narrow screens. Advanced controls remain progressively disclosed. Label GitHub's repository scope separately from Review
Agent activation. Live checks, stored state, and startup observations each show
their source and timing; background refresh must not replace an editor's draft.

In Settings the platform owner sets a deployment-wide limit of one or two
concurrent pull requests per repository. Distinguish that limit from parallel
jobs. Explain why reviews of the same pull request wait and how connection
capacity constrains a second review.

Team context stays visible near the top of the rail, and appears in the mobile navigation drawer. A member with one team enters that workspace automatically and sees
its name without a selector. Members of multiple teams use a searchable Astryx
popover; owners and admins can view all teams or select one. The picker shows team
names, repository counts, and a link to team management. Team and reporting-period
context follow console navigation. Platform administration pages identify their
scope in the page introduction.

Application integrations share Settings navigation with users and roles. State
the platform scope, distinguish aggregate and published-content grants, and show
expiry and revocation without an editable permission matrix.

Keep team details and model policy drafts isolated to the team and current access
context. Compare original, saved and draft values when a refresh detects a
conflict. Apply only edited fields to the latest team details and require a
separate save. Use one confirmation for leaving with either or both drafts.
State capacity in parallel jobs because one review can use several jobs.
Keep account credentials out of the model picker. A provider change clears the
model name and requires a new selection or an exact name.

Use Astryx motion for controls, dialogs and disclosures. The only extra animation
is a brief confirmation fade when motion is allowed. Keep focus and error text
usable with reduced motion. Show the shared loading skeleton while tables load.
Use the Neutral secondary icon token for field boundaries so empty controls
remain visible on both light and dark surfaces.

## Documentation review controls

[Documentation review](../docs/DOCUMENTATION_REVIEW.md) owns policy and
authority. Reuse this console's components and navigation.

Documentation reviews are a Workspace destination, not a setting to be hunted
for. The page answers which repositories run them and where each mode comes
from, states the deployment switch first because it overrides everything, and
hands each repository to the editor that already owns it rather than becoming a
second one. A phone gets the same fields as list rows instead of a table, because
a table would put the mode in a column the screen cannot show. The repository list reports the resolved mode, so the list and a
single repository share one precedence rule.

Team detail has a Documentation review section for the team's default mode. The
mode is a segmented control, not a menu: three or four mutually exclusive modes
are what the section is for, so they stay visible, with what "Inherit" resolves
to written beside them and the reason a viewer cannot change them carried by the
control's own disabled message. While the deployment switch is off, an owner can
reach it from the banner that says so.
Repository views expose a shared docs settings/detail section, reachable from team
repositories and repository activity as well as platform administration. Team
maintainers must not need the platform-only Access management page to change an
authorized repo override. Lead with effective mode, its inherited/explicit source
and readiness; keep rules, exclusions, ADR links and retained review evidence
progressively disclosed. The global control stays in owner-only Settings.

Show the affected inherited repositories and explicit exceptions before saving a
team default. Preserve settings drafts on refresh, keep input after recoverable
errors, and make read-only permissions clear. Mode and readiness have separate
labels: Automatic can be configured while waiting for rules or App permissions.
Repository rule/ADR changes go through GitHub; the panel provides source links and
a starter, not a second live policy editor.

Existing Activity, reader, Quality and authorized Usage views have a purpose
filter and links that retain team/repository/period context. Show exact selected
coverage and failure/skip reasons instead of a repository accuracy percentage.
Usage retains its platform-admin restriction and unknown token coverage. Reuse
current loading, empty, retry, freshness, focus, narrow-screen, light/dark and
reduced-motion behavior. Keep these controls in the existing navigation and visual system.

A save that worked is confirmed by a check in the theme's success colour beside
one sentence, announced once and entering on the fast band; every settings form
uses the same one. A link that leaves for GitHub opens in a new tab and says so.
Activity's reserved column widths add up to just under the console body at 1440
CSS pixels, so a row can be read without pushing the table sideways.

A render that fails, most often a lazily loaded page a deployment has replaced,
shows what to do about it rather than the framework's stack trace.
