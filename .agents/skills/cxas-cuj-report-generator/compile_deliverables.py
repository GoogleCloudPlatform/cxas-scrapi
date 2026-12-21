"""Unified GECX Master Ingestion Compiler for Dual Reports & Deliverables.

This script automates the compilation of both GECX reports (Comprehensive Full
and brief CUJ) and packages them into a zipped deliverables archive in one step.
"""
import typing

import argparse
import os
import shutil
import subprocess
import sys


# Diagnostics from grading.score_naturalness that indicate broken structure or
# code/markup leaks and remain blocking even when --channel=text.
_TEXT_BLOCKING_MARKERS = (
    "Transcript contains no turns.",
    "Transcript contains no Agent turns.",
    "Invalid tool_call type",
    "Invalid webhook_call type",
    "JSON syntax braces or brackets",
    "Key-value assignment pattern",
    "XML or HTML markup tags",
    "Robotic log parameter or flowchart marker",
    "Missing category header",
    "Missing scenario title",
    "Robotic category header",
    "Robotic scenario title",
)


def _is_text_blocking(diagnostic: str) -> bool:
    return any(marker in diagnostic for marker in _TEXT_BLOCKING_MARKERS)


def run_command(cmd: typing.Any, cwd: typing.Any=None) -> typing.Any:
    print(f"Running: {' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if result.returncode != 0:
        detail = (result.stderr or "").strip() or (result.stdout or "").strip()
        print(
            f"❌ Error executing command (exit {result.returncode}): {detail}",
            file=sys.stderr,
        )
        sys.exit(result.returncode)
    print(result.stdout)


def compile_deliverables() -> typing.Any:
    parser = argparse.ArgumentParser(
        description="GECX Unified Deliverables Compiler"
    )
    parser.add_argument(
        "--transcripts_dir",
        default="/tmp/evals/customer_outputs",
        help="Directory containing GECX naturalized transcripts",
    )
    parser.add_argument(
        "--scratch_dir",
        default="/tmp/gecx_scratch",
        help="Permanent scratch deliverables directory",
    )
    parser.add_argument(
        "--outputs_dir",
        default="/tmp/evals/customer_outputs",
        help="Staging outputs directory",
    )
    parser.add_argument(
        "--channel",
        choices=["voice", "text"],
        default="voice",
        help=(
            "Target channel. In 'text' mode, voice-only naturalness checks"
            " are non-blocking while structural and code-leak errors still"
            " block compilation."
        ),
    )
    parser.add_argument(
        "--project_name",
        default="CXAS CUJ Ingestion Campaign",
        help="Project display name for compiled HTML reports.",
    )
    parser.add_argument(
        "--report_heading",
        default="Critical User Journeys",
        help="Main heading for compiled HTML reports.",
    )
    parser.add_argument(
        "--title",
        default="CXAS CUJ Ingestion Report",
        help="HTML document title for compiled reports.",
    )

    args = parser.parse_args()
    args.transcripts_dir = os.path.abspath(args.transcripts_dir)
    args.scratch_dir = os.path.abspath(args.scratch_dir)
    args.outputs_dir = os.path.abspath(args.outputs_dir)
    os.makedirs(args.outputs_dir, exist_ok=True)

    skill_dir = os.path.dirname(os.path.abspath(__file__))
    construct_script = os.path.join(skill_dir, "construct_report.py")

    # Import compliance grader programmatically
    import pathlib

    sys.path.append(os.path.join(skill_dir, "evals/scripts/utils"))
    try:
        from grading import score_naturalness
    except ImportError as e:
        print(
            f"❌ Critical System Error: Failed to load GECX compliance grader: {e}",
            file=sys.stderr,
        )
        sys.exit(1)

    # 0. Run Programmatic Quality Gate
    print("\n=== 0. RUNNING PROGRAMMATIC COMPLIANCE & NATURALNESS GATE ===")
    transcripts_path = pathlib.Path(args.transcripts_dir)
    files = list(transcripts_path.glob("*.yaml")) + list(
        transcripts_path.glob("*.yml")
    )

    blocking_failures = 0
    advisory_warnings = 0

    for f in sorted(files):
        with open(f, "r") as file:
            content = file.read()

        scores = score_naturalness(content)
        for idx, (score, diagnostics) in enumerate(scores, 1):
            if score < 3:
                if args.channel == "voice":
                    is_blocking = True
                else:
                    is_blocking = any(_is_text_blocking(d) for d in diagnostics)
                level = "❌ Compliance Failure" if is_blocking else "⚠️ Advisory"
                print(
                    f"  {level}: {f.name} (Subintent #{idx}) failed"
                    f" quality gate (Score: {score}.0/3.0)!"
                )
                for diag in diagnostics:
                    print(f"     💥 {diag}")
                if is_blocking:
                    blocking_failures += 1
                else:
                    advisory_warnings += 1

    if blocking_failures:
        print(
            "\n❌ COMPILATION ABORTED! Programmatic Gate rejected"
            f" {blocking_failures} subintent(s) for"
            " styling/naming/payload failures.",
            file=sys.stderr,
        )
        print(
            "Please let the Ingestor Swarm self-heal these transcripts before"
            " proceeding.",
            file=sys.stderr,
        )
        sys.exit(1)
    if advisory_warnings:
        print(
            f"\n⚠️ {advisory_warnings} subintent(s) triggered non-blocking"
            " voice-naturalness checks; continuing because --channel=text."
        )
    else:
        print(
            f"🟢 Programmatic Gate Passed! All {len(files)} transcripts"
            " verified successfully at perfect 3.0/3.0 scores."
        )

    temp_full_html = os.path.join(args.outputs_dir, "gecx_customer_report.html")
    temp_cuj_html = os.path.join(args.outputs_dir, "gecx_cuj_report.html")

    scratch_transcripts_dir = os.path.join(
        args.scratch_dir, "customer_campaign_deliverables/transcripts"
    )
    scratch_dashboard_dir = os.path.join(
        args.scratch_dir, "customer_campaign_deliverables/dashboard"
    )

    # 1. Compile Comprehensive Full Report
    print("\n=== 1. COMPILING COMPREHENSIVE FULL REPORT ===")
    cmd_full = [
        sys.executable,
        construct_script,
        f"--transcripts_dir={args.transcripts_dir}",
        f"--output_file={temp_full_html}",
        "--cuj_report=False",
        f"--report_heading={args.report_heading}",
        f"--project_name={args.project_name}",
        "--index_title=Critical User Journeys Dashboard",
        (
            "--intro_context=Autonomous ingestion and synthesis of"
            f" {args.project_name} ({args.channel} channel) flows."
        ),
        (
            "--intro_goal=Compile high-fidelity natural dialogue transcripts"
            " with quality verification."
        ),
        f"--title={args.title}",
    ]
    run_command(cmd_full)

    # 2. Compile Brief CUJ Report
    print("\n=== 2. COMPILING BRIEF CUJ REPORT ===")
    cmd_cuj = [
        sys.executable,
        construct_script,
        f"--transcripts_dir={args.transcripts_dir}",
        f"--output_file={temp_cuj_html}",
        "--cuj_report=True",
        f"--report_heading={args.report_heading} (Brief)",
        f"--project_name={args.project_name}",
        "--index_title=Core Critical User Journeys Dashboard",
        (
            "--intro_context=Brief executive dashboard displaying up to 3 core"
            " conversational pathways per CUJ."
        ),
        (
            "--intro_goal=Compile a brief visual report limiting examples to at"
            " most 3 core journeys."
        ),
        f"--title={args.title} (Brief)",
    ]
    run_command(cmd_cuj)

    # 3. Port to Permanent Deliverables Workspace
    print("\n=== 3. PORTING TO PERMANENT DELIVERABLES FOLDER ===")
    os.makedirs(scratch_transcripts_dir, exist_ok=True)
    os.makedirs(scratch_dashboard_dir, exist_ok=True)

    # Copy YAML transcripts (.yaml and .yml)
    for f in sorted(files):
        shutil.copy2(f, os.path.join(scratch_transcripts_dir, f.name))

    # Copy compiled HTML dashboards
    run_command(
        [
            "cp",
            "-r",
            temp_full_html,
            os.path.join(scratch_dashboard_dir, "gecx_customer_report.html"),
        ]
    )
    run_command(
        [
            "cp",
            "-r",
            temp_cuj_html,
            os.path.join(scratch_dashboard_dir, "gecx_cuj_report.html"),
        ]
    )
    print("Porting completed successfully!")

    # 4. Zipping Permanent Workspace
    print("\n=== 4. PACKAGING DELIVERABLES COMPRESSION ZIP ===")
    zip_path = os.path.join(
        args.outputs_dir, "customer_campaign_deliverables.zip"
    )
    if os.path.exists(zip_path):
        os.remove(zip_path)

    run_command(
        ["zip", "-r", "-q", zip_path, "customer_campaign_deliverables"],
        cwd=args.scratch_dir,
    )
    print(f"Zip package compiled successfully at: {zip_path}")

    print(
        "\n🎉 SUCCESS! Both GECX reports and the deliverables archive have been"
        " unified and locked successfully!"
    )


if __name__ == "__main__":
    compile_deliverables()
