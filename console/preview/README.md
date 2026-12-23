# Astryx console preview

This screen preserves the accepted Astryx Neutral design in light and dark
modes. It uses illustrative pull requests and has no API connection.
Search, team and status filtering, theme switching, and navigation collapse are
interactive. Activity is the only preview destination.
Search accepts a PR number with or without `#`. Clearing filters keeps the
selected team workspace and returns focus to search. On narrow screens the
request list keeps the status, model connection and update time visible.

From the repository root:

```sh
npm --prefix console ci
npm --prefix console run build:preview
npm --prefix console run serve:preview
```

Open <http://127.0.0.1:8092>. For development, use `npm --prefix console run dev:preview`.
The separate Vite configuration has no backend proxy. The production build does
not include this entry, and the admin image excludes preview sources and outputs.
The production console uses the same upstream Neutral theme.

The direction follows the supplied Notara and Dokploy references: quiet neutral
surfaces, a compact sidebar, visible team context, and a table that keeps review
requests easy to scan. Astryx owns controls, spacing, typography, focus behavior,
and the responsive navigation drawer. Figtree fonts are served locally.

The content stays aligned with the rail and stops growing at 1440 CSS pixels.
With less than 960 CSS pixels available in the results panel, an Astryx list
shows each request's title, repository, PR number, status, model and update time.
The table returns as the panel widens. Empty results use Astryx's announced
empty state with a clear action that remains within the viewport.

Both entry points import `@astryxdesign/theme-neutral/built` and its
shared `src/theme.css` import entry (reset, Core, then Neutral). The pinned upstream package owns all theme tokens, component
overrides, icons, and licensing; no copied palette or theme is maintained.

Astryx Core, Neutral, StyleX's runtime, Lucide, and Figtree are production
dependencies. The CLI remains a development dependency. The preview has no
production route and is excluded from the admin image context. The full
lockfile remains the build inventory.

Astryx relies on modern CSS anchor positioning for selectors and other popovers.
See the installed CLI's `npm --prefix console run astryx -- docs browser-support`
for its current browser tiers. Use the documented modern-browser baseline for the console.

`scripts/check_admin.sh` validates both builds with strict TypeScript and runs
the existing console tests. Visual and interaction checks at desktop and narrow
widths remain required before adopting the design.
