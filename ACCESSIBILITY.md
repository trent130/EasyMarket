# Accessibility

EasyMarket is a marketplace for students, and a barrier in the product can
exclude someone entirely. Accessibility is treated as a product requirement,
not an afterthought.

## Our commitment

- Aim for **WCAG 2.2 level AA** on user-facing surfaces.
- Prefer semantic HTML, visible focus, keyboard operability, sufficient
  contrast, and reduced motion when the operating system requests it.
- Treat an accessibility report with the same priority as a functional bug.

## Supported environments

The backend serves two kinds of surfaces:

- **JSON / WebSocket API**: client-agnostic. Any conforming client (the
  Next.js frontend, the Django admin, scripts) can consume it; accessibility of
  the API itself means clear, machine-readable error messages.
- **Server-rendered HTML** (Django admin and legacy templates): current
  evergreen browsers (Chrome, Firefox, Safari, Edge). Django admin follows
  upstream Django's own accessibility support.

We do not ship a native mobile app. The user-facing UI lives in the
[EasyMarket frontend](https://github.com/trent130/EasyMarket-frontend), whose
accessibility statement covers the browser matrix and assistive-technology
support.

## Known limitations

- There has been no formal external WCAG audit of the backend's HTML surfaces.
- The Django admin is maintained by the Django project; issues specific to it
  may need an upstream report as well.
- Some older templates predate the current design review and may still have
  unlabeled controls or inconsistent focus styles.
- API error payloads are plain text/JSON; they are readable by assistive
  technology but are not localized.

## Reporting a barrier

Please open a GitHub issue titled `Accessibility: <short summary>` and add the
`accessibility` label. Include:

- The page, URL, or endpoint involved.
- What you expected and what happened instead.
- Browser, operating system, and assistive technology (for example NVDA on
  Firefox, VoiceOver on Safari).
- Steps to reproduce, plus a screenshot or recording when possible.

If the report contains personal or sensitive information, email the maintainer
address in the [README](README.md) instead. Security issues go through
[SECURITY.md](SECURITY.md), never a public issue.

We triage accessibility reports with other bugs, and will say in the issue when
a fix ships or when something is a documented limitation.

## Contributing

Accessibility fixes are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) and
[docs/code-size-rules.md](docs/code-size-rules.md) before opening a pull
request.
