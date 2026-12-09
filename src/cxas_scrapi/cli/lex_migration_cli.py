# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Argparse registration and handler for `cxas migrate lex`."""

from __future__ import annotations

import argparse
import sys


def handle_migrate_lex(args: argparse.Namespace) -> None:
    """Handles the `cxas migrate lex` subcommand."""
    from cxas_scrapi.migration.lex.cli import run_lex_migration

    exit_code = run_lex_migration(args)
    if exit_code != 0:
        sys.exit(exit_code)


def register(subparsers: argparse._SubParsersAction) -> None:
    """Registers the `lex` subcommand under `cxas migrate`."""
    from cxas_scrapi.migration.lex.cli import add_lex_arguments

    parser_migrate_lex = subparsers.add_parser(
        "lex",
        help=(
            "Migrate Amazon Lex (V2 .zip/dir & V1 .json), AWS Lambda "
            "handlers, and Amazon Connect flows to CXAS 2.0."
        ),
        formatter_class=argparse.RawTextHelpFormatter,
    )
    add_lex_arguments(parser_migrate_lex)
    parser_migrate_lex.set_defaults(func=handle_migrate_lex)
