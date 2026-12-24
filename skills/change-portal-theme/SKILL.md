---
name: change-portal-theme
description: Change the visual theme of the agent web portal on user demand — colors, fonts, borders, dark/light base, and full re-skins. Use whenever the user asks to restyle the portal, switch between dark/light, apply a preset (Dracula, Nord, Spotify, GitHub, Stripe, Solarized, Snowflake, Minimal), tweak primary/background/text colors, change fonts (incl. Google Fonts or custom font files), adjust border radius, or align the portal to a brand. Triggers: "change the portal theme", "make the portal dark/light", "use the X theme", "change colors", "change font", "make it look like Y", "rebrand the portal".
---

# Change the portal theme

Every colour, font and radius in the portal (charts included) comes from the CSS custom properties defined in the `:root` block of `app/static/style.css`. A theme is a set of overrides for those tokens.

## Where to edit

**Only file to touch:** `/agent/app/static/theme.css` (loaded after `style.css`). Put the overrides in its `:root { … }` block. Do not edit `style.css` or hard-code colours in tab modules.

## Tokens

| Tokens | Meaning |
|--------|---------|
| `--theme-mode` | `dark` or `light` — native controls and chart/tooltip base |
| `--bg`, `--bg-elev` | Page background, sidebar/code background |
| `--surface`, `--surface-2`, `--surface-3` | Cards, inputs/hover, strongest surface |
| `--border`, `--border-strong` | Borders |
| `--text`, `--text-2`, `--muted`, `--faint` | Text, from strongest to weakest |
| `--primary`, `--primary-strong`, `--primary-ink`, `--primary-soft`, `--link` | Brand colour, hover, text on primary, 14% tint, links |
| `--info`, `--success`, `--warning`, `--danger`, `--accent` (each with `-soft`) | Status colours and their 14% tints |
| `--radius-sm`, `--radius`, `--radius-lg`, `--shadow` | Shape |
| `--font`, `--mono` | Font stacks |

## Presets

| Preset | Mode | bg / surface | text | border | primary | link | success | warning | danger | info | accent | radius | font |
|--------|------|--------------|------|--------|---------|------|---------|---------|--------|------|--------|--------|------|
| dracula | dark | `#282a36` / `#21222c` | `#f8f8f2` | `#44475a` | `#bd93f9` | `#8be9fd` | `#50fa7b` | `#f1fa8c` | `#ff5555` | `#8be9fd` | `#ff79c6` | 8px | Fira Sans |
| github | light | `#ffffff` / `#f6f8fa` | `#1f2328` | `#d0d7de` | `#0969da` | `#0969da` | `#1a7f37` | `#bf8700` | `#cf222e` | `#0969da` | `#8250df` | 6px | Inter |
| minimal | dark | `#18181b` / `#27272a` | `#fafafa` | `#3f3f46` | `#6366f1` | `#818cf8` | `#22c55e` | `#f59e0b` | `#ef4444` | `#6366f1` | `#8b5cf6` | 6px | Inter |
| nord | dark | `#2e3440` / `#3b4252` | `#eceff4` | `#4c566a` | `#88c0d0` | `#81a1c1` | `#a3be8c` | `#ebcb8b` | `#bf616a` | `#81a1c1` | `#b48ead` | 4px | Inter |
| snowflake | light | `#ffffff` / `#f4f9fc` | `#11567f` | `#d0e8f2` | `#29b5e8` | `#29b5e8` | `#36b37e` | `#ffab00` | `#de350b` | `#29b5e8` | `#6554c0` | 8px | Inter |
| solarized-light | light | `#fdf6e3` / `#eee8d5` | `#657b83` | `#93a1a1` | `#268bd2` | `#268bd2` | `#859900` | `#b58900` | `#dc322f` | `#268bd2` | `#6c71c4` | 4px | Source Sans 3 |
| spotify | dark | `#191414` / `#282828` | `#ffffff` | `#404040` | `#1db954` | `#1db954` | `#1db954` | `#ffb86c` | `#ff5555` | `#509bf5` | `#b3b3b3` | 8px | Inter |
| stripe | light | `#ffffff` / `#f6f9fc` | `#425466` | `#e3e8ee` | `#635bff` | `#635bff` | `#1a7f37` | `#bf8700` | `#cf222e` | `#00a3cc` | `#635bff` | 8px | Inter |

Derive the tokens a preset does not list: `--surface-2`/`--surface-3` step a little further from `--bg`; `--text-2`/`--muted`/`--faint` blend `--text` toward `--bg`; `-soft` tokens are the base colour at 14% opacity; `--primary-ink` is whatever reads on `--primary`.

**Emoji / title:** `PORTAL_ICON` and `PORTAL_TITLE` in `app/main.py`.

## Decision flow

1. **Preset named** ("use Dracula", "make it Spotify-like") → apply its row.
2. **Dark / light flip** → set `--theme-mode` and override all background, surface, border and text tokens together.
3. **Specific tweak** (brand color, font, radius) → override just those tokens.
4. **Ambiguous request** ("make it nicer") → offer 2–3 presets before editing.

## Fonts

- **Google Fonts:** add `@import url("https://fonts.googleapis.com/css2?family=…&display=swap");` as the first line of `theme.css`, then set `--font` / `--mono`.
- **Self-hosted:** put the font file in `app/static/`, declare `@font-face` with a relative `url("file.woff2")` in `theme.css`, then set the token.

## Checklist before declaring done

- [ ] Only `app/static/theme.css` (and font files) changed.
- [ ] Text is readable on every surface, including buttons (`--primary-ink` on `--primary`).
- [ ] `curl -s http://localhost:8081/app/static/theme.css` returns the new file (no restart needed).
- [ ] `git add app/static/theme.css`.
- [ ] User told to reload the browser tab.
