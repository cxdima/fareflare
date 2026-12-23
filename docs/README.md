# Fareflare documentation

## Use or self-host Fareflare

- [Public domain and access](PUBLIC_LAUNCH.md): HTTPS, signup, naming migration and abuse controls.

- [Setup and supported flights](FAREFLARE.md): local installation, collection,
  account configuration, and deployment prerequisites.
- [API, MCP, and webhooks](INTEGRATIONS.md): integration contracts, authentication,
  signatures, and delivery behavior.
- [Account preferences](ACCOUNT_PREFERENCES.md): time zones, regional formatting,
  Telegram message styles and templates, muting, opt-in diagnostics and their
  API/MCP contract.
- [Telegram guide](TELEGRAM.md): connect once, manage flights and alert rules,
  review prices, and control messages in chat.
- [Check prices in Chrome](CHROME_EXTENSION.md): the extension that opens the flights in an
  admin's own Chrome while Google refuses the worker.
- [Operations](OPERATIONS.md): account email (SES), Terraform, image releases, Telegram,
  monitoring, and recovery.

## Contribute

- [Contribution guide](../CONTRIBUTING.md): code organization, tests, and pull requests.
- [Architecture](ARCHITECTURE_REVIEW.md): quote identity, module boundaries, and
  the patterns used by the application.
- [Frontend guide](../web/README.md): Angular development and browser tests.
- [Design system](../DESIGN.md), [design research](DESIGN_RESEARCH.md), and
  [brand assets](BRAND_ASSETS.md): visual decisions and asset provenance.
- [Security policy](../SECURITY.md): private vulnerability reporting and deployment practices.

## Status and evidence

- [Changelog](../CHANGELOG.md): what changed in each release, with upgrade notes.
- [Development status](DEVELOPMENT_STATUS.md): implemented capabilities and remaining work.
- [Workspace design verification](UI_REFINEMENT_VERIFICATION.md): visual review,
  responsive controls, settings sections and release checks.
- [Telegram verification](TELEGRAM_VERIFICATION.md): current local/package checks,
  deployment evidence and outstanding live checks.
- [Personal settings verification](SETTINGS_VERIFICATION.md): the prior settings
  release's tests, packaged images, visual review and deployment status.
- [Frontend stack audit](STACK_AUDIT.md): Angular/Bootstrap runtime checks and the
  shared script-free API reference.
- [History release verification](HISTORY_RELEASE_VERIFICATION.md): recorded history,
  collection, onboarding and pagination checks.
- [Website verification](WEBSITE_VERIFICATION.md): frontend and account-flow checks.
- [Collector and integration verification](RELEASE_VERIFICATION.md): observed
  behavior and the limits of those checks.
- [Collector research](research/): redacted evidence supporting the current
  provider capabilities.
