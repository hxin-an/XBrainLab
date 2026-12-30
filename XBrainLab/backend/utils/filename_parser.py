"""Filename parsing utilities for extracting subject and session metadata."""

import os
import re

from XBrainLab.backend.utils.logger import logger


class FilenameParser:
    """Read (subject, session) from folders or a filename without its extension."""

    @staticmethod
    def parse_by_split(
        filename: str, separator: str, sub_idx: int, sess_idx: int
    ) -> tuple[str, str]:
        """Use one-based field numbers, returning '-' for missing fields."""
        parts = os.path.splitext(filename)[0].split(separator)

        def field(index: int) -> str:
            offset = index - 1
            return parts[offset] if 0 <= offset < len(parts) else "-"

        return field(sub_idx), field(sess_idx)

    @staticmethod
    def parse_by_regex(
        filename: str, pattern: str, sub_group: int, sess_group: int
    ) -> tuple[str, str]:
        """Select numeric capture groups, using '-' for a missing group or pattern."""
        stem = os.path.splitext(filename)[0]
        try:
            match = re.search(pattern, stem)
        except re.error as exc:
            logger.debug("Failed to parse filename by regex: %s", exc)
            return "-", "-"
        logger.debug("DEBUG: pattern='%s', name='%s'", pattern, stem)
        if match is None:
            return "-", "-"
        groups = match.groups()
        logger.debug("DEBUG: groups=%s", groups)
        subject = match.group(sub_group) if sub_group <= len(groups) else "-"
        session = match.group(sess_group) if sess_group <= len(groups) else "-"
        return subject, session

    @staticmethod
    def parse_by_folder(filepath: str) -> tuple[str, str]:
        """Treat a parent containing 'ses' as a session under a subject folder."""
        try:
            parent = os.path.dirname(filepath)
            name = os.path.basename(parent)
            grandparent = os.path.basename(os.path.dirname(parent))
            if "ses" in name.lower():
                return grandparent, name
        except (OSError, ValueError) as exc:
            logger.debug("Failed to parse filename by folder: %s", exc)
            return "-", "-"
        return name, "-"

    @staticmethod
    def parse_by_fixed_position(
        filename: str, sub_start: int, sub_len: int, sess_start: int, sess_len: int
    ) -> tuple[str, str]:
        """Read one-based slices, returning '-' for empty or out-of-range fields."""
        stem = os.path.splitext(filename)[0]

        def field(start: int, length: int) -> str:
            offset = start - 1
            if not 0 <= offset < len(stem):
                return "-"
            return stem[offset : offset + length] or "-"

        subject = "-"
        try:
            subject = field(sub_start, sub_len)
            return subject, field(sess_start, sess_len)
        except (IndexError, ValueError) as exc:
            logger.debug("Failed to parse filename by fixed position: %s", exc)
            return subject, "-"
