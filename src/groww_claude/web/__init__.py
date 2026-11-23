"""Web layer: one blueprint per feature. To add a feature, write a module with a `bp`
Blueprint and list it here."""

from . import account, decisions, journal, pages, strategies, watchlists

BLUEPRINTS = [
    pages.bp,
    account.bp,
    watchlists.bp,
    strategies.bp,
    decisions.bp,
    journal.bp,
]
