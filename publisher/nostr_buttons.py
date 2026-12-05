"""Adds the Nostr button to channel posts already published: python -m publisher.nostr_buttons [--apply]."""
import sys

from .main import refresh_telegram_buttons

if __name__ == "__main__":
    apply = "--apply" in sys.argv
    for folder, message, nostr_url in refresh_telegram_buttons(apply=apply):
        print(f"{'updated' if apply else 'would update'} {message} ({folder}) -> {nostr_url}")
