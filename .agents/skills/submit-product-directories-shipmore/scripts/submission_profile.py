#!/usr/bin/env python3
"""Small, deterministic mappings for verified Product submission data."""

from __future__ import annotations


class SubmissionProfileError(ValueError):
    """Raised when a required verified profile field cannot be mapped."""


def split_founder_name(founder_name: str) -> tuple[str, str]:
    """Map a verified full founder name to First Name and Last Name fields.

    The first token is the first name and all remaining tokens stay together as
    the last name. A single-token name is insufficient when both fields are
    required and must be completed in Shipmore before submission.
    """
    parts = (founder_name or '').strip().split()
    if len(parts) < 2:
        raise SubmissionProfileError(
            'verified full founder name must include First Name and Last Name'
        )
    return parts[0], ' '.join(parts[1:])


def founder_name_fields(founder_name: str) -> dict[str, str]:
    """Return browser form field values derived from a verified full name."""
    first_name, last_name = split_founder_name(founder_name)
    return {'firstName': first_name, 'lastName': last_name}
