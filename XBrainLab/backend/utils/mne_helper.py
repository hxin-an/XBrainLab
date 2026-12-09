"""MNE-Python helper functions for montage queries and channel position lookups."""

import mne


def get_builtin_montages():
    """Return a list of built-in MNE standard montage names.

    Returns:
        A list of strings, each being a valid montage name
        (e.g., ``'standard_1020'``).

    """
    return mne.channels.get_builtin_montages()


def get_montage_positions(montage_name: str) -> dict:
    """Return the full position dictionary for a standard montage.

    Args:
        montage_name: Name of the standard montage (e.g., ``'standard_1020'``).

    Returns:
        A dictionary containing channel positions and other montage metadata,
        as returned by :meth:`mne.channels.DigMontage.get_positions`.

    """
    montage = mne.channels.make_standard_montage(montage_name)
    return montage.get_positions()
