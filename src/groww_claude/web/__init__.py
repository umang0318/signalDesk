"""Web layer: one blueprint per feature. To add a feature, write a module with a `bp`
Blueprint and list it here."""

from . import (
    account,
    compare,
    decisions,
    forecast,
    intraday,
    journal,
    pages,
    prediction,
    scanner,
    strategies,
    watchlists,
)

BLUEPRINTS = [
    pages.bp,
    account.bp,
    watchlists.bp,
    strategies.bp,
    compare.bp,
    forecast.bp,
    prediction.bp,
    scanner.bp,
    intraday.bp,
    decisions.bp,
    journal.bp,
]
