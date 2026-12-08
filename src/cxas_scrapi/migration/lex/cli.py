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

"""CLI for the Amazon Lex (V2 & V1) to Google CXAS 2.0 migration engine."""

from __future__ import annotations

import argparse
import sys

from .converter import LexToCXASConverter
from .dep_analyzer import LexDependencyAnalyzer
from .parser import LexParser
from .scaffolder import CXASFoundryScaffolder


def add_lex_arguments(
    parser: argparse.ArgumentParser,
) -> argparse.ArgumentParser:
    """Attaches Amazon Lex migration flags to an argparse parser."""
    parser.add_argument(
        "--source",
        required=True,
        help=(
            "Path to Amazon Lex V2 .zip archive, extracted V2 directory, "
            "or V1 .json export."
        ),
    )
    parser.add_argument(
        "--target-name",
        default=None,
        help=(
            "Target CXAS application display name (defaults to source Lex "
            "bot name)."
        ),
    )
    parser.add_argument(
        "--target-dir",
        default="./output/lex_migrated",
        help="Output directory root for the generated CXAS Foundry workspace.",
    )
    parser.add_argument(
        "--lambda-dir",
        default=None,
        help=(
            "Optional directory or file path containing AWS Lambda "
            "fulfillment/validation scripts (.py / .js)."
        ),
    )
    parser.add_argument(
        "--lambda-target",
        choices=["python-tools", "cloud-run", "both"],
        default="both",
        help=(
            "How to translate AWS Lambda handlers: native CXAS Python tools, "
            "Google Cloud Run + OpenAPI 3.0 toolsets, or both."
        ),
    )
    parser.add_argument(
        "--cloud-run-url",
        default="https://lex-fulfillment-service-uc.a.run.app",
        help="Base URL for generated Cloud Run OpenAPI 3.0 toolset.",
    )
    parser.add_argument(
        "--connect-flow",
        default=None,
        help=(
            "Optional Amazon Connect contact flow JSON path for pre-Lex "
            "greeting and attribute extraction."
        ),
    )
    parser.add_argument(
        "--grouping-json",
        default=None,
        help=(
            "Optional path to a reviewed <target>_grouping.json manifest for "
            "custom N->M sub-agent consolidation."
        ),
    )
    parser.add_argument(
        "--modality",
        choices=["audio", "text"],
        default="audio",
        help="Primary interaction modality (audio or text).",
    )
    parser.add_argument(
        "--model",
        default="gemini-composite-v2",
        help=(
            "Target CXAS model (e.g., gemini-composite-v2, "
            "gemini-3.1-flash-live, gemini-3-flash)."
        ),
    )
    parser.add_argument(
        "--architecture",
        choices=["hub-and-spoke", "preserve-hierarchy"],
        default="hub-and-spoke",
        help="Target multi-agent topology.",
    )
    parser.add_argument(
        "--project-id",
        default="your-gcp-project",
        help="GCP Project ID written to gecx-config.json.",
    )
    parser.add_argument(
        "--location",
        default="us",
        help="GCP CXAS location (us or eu) written to gecx-config.json.",
    )
    parser.add_argument(
        "--preview-only",
        action="store_true",
        help=(
            "Generate pre-flight dependency tree, HTML preview, and IRBundle "
            "without writing full cxas_app files."
        ),
    )
    parser.add_argument(
        "--stage",
        choices=["all", "stage-0", "stage-1", "stage-2", "stage-3", "lint"],
        default="all",
        help="Execute a specific pipeline stage or the complete pipeline.",
    )
    return parser


def build_arg_parser() -> argparse.ArgumentParser:
    """Builds the standalone CLI argument parser for Amazon Lex migration."""
    parser = argparse.ArgumentParser(
        prog="cxas migrate lex",
        description=(
            "Migrate Amazon Lex (V2 .zip/dir & V1 .json) + AWS Lambda bots "
            "to Google CXAS 2.0 Multi-Agent workspaces."
        ),
    )
    return add_lex_arguments(parser)


def run_lex_migration(args: argparse.Namespace) -> int:
    """Executes the Amazon Lex migration pipeline from parsed CLI args."""
    print(f"[Stage 0] Parsing Amazon Lex source: {args.source}")
    lex_parser = LexParser(
        source_path=args.source,
        lambda_dir=args.lambda_dir,
        connect_flow_path=args.connect_flow,
    )
    bot_ir = lex_parser.parse()
    dep_analyzer = LexDependencyAnalyzer(bot_ir)

    print(
        "[Stage 1] Running N->M Intent Consolidation & Variable "
        "Deduplication (<=95 cap)..."
    )
    converter = LexToCXASConverter(
        bot_ir=bot_ir,
        target_name=args.target_name,
        modality=args.modality,
        model=args.model,
        architecture=args.architecture,
        lambda_target=args.lambda_target,
        cloud_run_base_url=args.cloud_run_url,
        grouping_json_path=args.grouping_json,
    )
    app_ir = converter.convert()

    print(
        "\n" + dep_analyzer.render_ascii_tree(app_ir.grouping_manifest) + "\n"
    )

    scaffolder = CXASFoundryScaffolder(
        bot_ir=bot_ir,
        app_ir=app_ir,
        output_root=args.target_dir,
        project_id=args.project_id,
        location=args.location,
    )

    is_preview = args.preview_only or args.stage in ("stage-0", "stage-1")
    result = scaffolder.scaffold(preview_only=is_preview)

    if is_preview:
        print(f"[Preview Complete] HTML Tree Preview: {result['preview_html']}")
        print(
            f"[Preview Complete] Grouping Manifest: {result['grouping_json']}"
        )
        print(f"[Preview Complete] IRBundle JSON:     {result['ir_json']}")
        return 0

    print(
        "[Stage 2 & 3] Scaffolded CXAS 2.0 Foundry Workspace: "
        f"{result['workspace_dir']}"
    )
    print(f"  ├── CXAS App Bundle:    {result['cxas_app_dir']}")
    print(f"  ├── IRBundle JSON:      {result['ir_json']}")
    print(f"  ├── Grouping Manifest:  {result['grouping_json']}")
    print(f"  ├── HTML Tree Preview:  {result['preview_html']}")
    print(f"  ├── Migration Report:   {result['migration_report']}")
    lint_status = (
        "PASSED (0 errors, 0 warnings)"
        if result["lint_passed"]
        else (
            f"FAILED ({result['lint_errors']} errors, "
            f"{result['lint_warnings']} warnings)"
        )
    )
    print(f"  └── Linter Gate Status: {lint_status}")

    return 0 if result["lint_passed"] else 1


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for the Amazon Lex to CXAS 2.0 migration engine."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return run_lex_migration(args)


if __name__ == "__main__":
    sys.exit(main())
