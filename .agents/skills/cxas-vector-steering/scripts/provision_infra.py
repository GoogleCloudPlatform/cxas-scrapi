# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0

"""Turnkey GCP Infrastructure Provisioner for Vector Steering."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import requests

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from config_loader import (  # noqa: E402
    RESOURCES_DIR,
    EnvironmentSpec,
    VectorSteeringConfig,
    advise_vector_configuration,
    load_intents_catalog,
    load_vector_steering_config,
)
from embed_and_sync import (  # noqa: E402
    _RestLroHandle,
    generate_embeddings_jsonl,
    get_access_token,
    get_credentials,
    upload_gcs_resumable,
    validate_embeddings_jsonl,
)

REQUIRED_APIS = [
    "aiplatform.googleapis.com",
    "cloudfunctions.googleapis.com",
    "run.googleapis.com",
    "artifactregistry.googleapis.com",
    "cloudbuild.googleapis.com",
    "storage.googleapis.com",
]


def run_cmd(cmd: list[str], *, dry_run: bool = False) -> None:
    """Executes a validated CLI command array safely with shell=False."""
    printable = " ".join(cmd)
    if dry_run:
        print(f"  [DRY-RUN] {printable}")
        return
    print(f"  [EXEC] {printable}")
    subprocess.run(cmd, check=True)


def ensure_bucket(env: EnvironmentSpec, *, dry_run: bool = False) -> None:
    bucket_uri = f"gs://{env.bucket_name}"
    if dry_run:
        print(
            f"  [DRY-RUN] Ensure hardened GCS bucket {bucket_uri} in {env.location}"
        )
        return

    probe = subprocess.run(
        [
            "gcloud",
            "storage",
            "buckets",
            "describe",
            bucket_uri,
            "--project",
            env.project_id,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if probe.returncode == 0:
        print(f"  GCS bucket {bucket_uri} already exists.")
        return

    run_cmd(
        [
            "gcloud",
            "storage",
            "buckets",
            "create",
            bucket_uri,
            f"--location={env.location}",
            f"--project={env.project_id}",
            "--uniform-bucket-level-access",
            "--public-access-prevention",
        ],
        dry_run=False,
    )


def _vertex_headers(creds: Any, project_id: str) -> dict[str, str]:
    token = get_access_token(creds)
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    quota_proj = getattr(creds, "quota_project_id", None) or project_id
    if quota_proj:
        headers["x-goog-user-project"] = str(quota_proj)
    return headers


def _should_regenerate_embeddings(
    cfg: VectorSteeringConfig, *, force: bool = False
) -> bool:
    """Returns True if local embeddings are missing, stale, or mismatched."""
    if force or not os.path.exists(cfg.embeddings_jsonl):
        return True
    emb_mtime = os.path.getmtime(cfg.embeddings_jsonl)
    for src_path in (cfg.corpus_csv, cfg.intents_catalog_path):
        if (
            src_path
            and os.path.exists(src_path)
            and os.path.getmtime(src_path) > emb_mtime
        ):
            return True
    try:
        with open(cfg.embeddings_jsonl, encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                rec = json.loads(stripped)
                emb = rec.get("embedding")
                if (
                    not isinstance(emb, list)
                    or len(emb) != cfg.embedding_dimensions
                ):
                    return True
                break
    except (OSError, json.JSONDecodeError, TypeError):
        return True
    return False


def _provision_vertex_index_and_endpoint_rest(
    cfg: VectorSteeringConfig,
    env: EnvironmentSpec,
    gcs_delta_uri: str,
    creds: Any,
) -> tuple[str, str]:
    """Provisions Vertex AI Vector Search Index + Endpoint via pure REST API."""
    base = (
        f"https://{env.location}-aiplatform.googleapis.com/v1/"
        f"projects/{env.project_id}/locations/{env.location}"
    )

    if env.resolved_index_name:
        index_resource_name = env.resolved_index_name
    else:
        algo_cfg: dict[str, Any] = (
            {"bruteForceConfig": {}}
            if env.index_algorithm == "BRUTE_FORCE"
            else {
                "treeAhConfig": {
                    "leafNodeEmbeddingCount": str(
                        env.leaf_node_embedding_count
                    ),
                    "leafNodesToSearchPercent": env.leaf_nodes_to_search_percent,
                }
            }
        )
        index_body: dict[str, Any] = {
            "displayName": env.index_display_name,
            "description": f"Vector Steering {env.index_algorithm} Intent Index ({env.env_name})",
            "indexUpdateMethod": env.index_update_method,
            "metadata": {
                "contentsDeltaUri": gcs_delta_uri,
                "config": {
                    "dimensions": cfg.embedding_dimensions,
                    "approximateNeighborsCount": env.approximate_neighbors_count,
                    "distanceMeasureType": env.distance_measure_type,
                    "shardSize": env.shard_size,
                    "algorithmConfig": algo_cfg,
                },
            },
        }
        headers = _vertex_headers(creds, env.project_id)
        resp = requests.post(
            f"{base}/indexes", headers=headers, json=index_body, timeout=60
        )
        if resp.status_code not in (200, 201):
            raise RuntimeError(
                f"Failed to create Vertex AI Index ({resp.status_code}): {resp.text}"
            )
        op_name = resp.json().get("name", "")
        print(f"  Waiting for Vertex AI Index creation LRO: {op_name}")
        res = _RestLroHandle(
            op_name, env.location, headers, creds=creds
        ).result()
        index_resource_name = str(res.get("name", ""))

    if env.index_endpoint_id:
        endpoint_resource_name = (
            env.index_endpoint_id
            if env.index_endpoint_id.startswith("projects/")
            else f"projects/{env.project_id}/locations/{env.location}/indexEndpoints/{env.index_endpoint_id}"
        )
    else:
        ep_body: dict[str, Any] = {"displayName": env.endpoint_display_name}
        if env.public_endpoint_enabled:
            ep_body["publicEndpointEnabled"] = True
        else:
            ep_body["network"] = env.vpc_network
        headers = _vertex_headers(creds, env.project_id)
        ep_resp = requests.post(
            f"{base}/indexEndpoints", headers=headers, json=ep_body, timeout=60
        )
        if ep_resp.status_code not in (200, 201):
            raise RuntimeError(
                f"Failed to create IndexEndpoint ({ep_resp.status_code}): {ep_resp.text}"
            )
        ep_op = ep_resp.json().get("name", "")
        print(f"  Waiting for Vertex AI IndexEndpoint creation LRO: {ep_op}")
        ep_res = _RestLroHandle(
            ep_op, env.location, headers, creds=creds
        ).result()
        endpoint_resource_name = str(ep_res.get("name", ""))

    headers = _vertex_headers(creds, env.project_id)
    ep_get = requests.get(
        f"https://{env.location}-aiplatform.googleapis.com/v1/{endpoint_resource_name}",
        headers=headers,
        timeout=30,
    )
    ep_get.raise_for_status()
    deployed = ep_get.json().get("deployedIndexes") or []
    already_deployed = any(
        d.get("id") == env.deployed_index_id for d in deployed
    )
    if not already_deployed:
        deploy_body = {
            "deployedIndex": {
                "id": env.deployed_index_id,
                "index": index_resource_name,
                "displayName": env.deployed_index_id,
                "dedicatedResources": {
                    "machineSpec": {"machineType": env.machine_type},
                    "minReplicaCount": env.min_replicas,
                    "maxReplicaCount": env.max_replicas,
                },
            }
        }
        headers = _vertex_headers(creds, env.project_id)
        dep_resp = requests.post(
            f"https://{env.location}-aiplatform.googleapis.com/v1/"
            f"{endpoint_resource_name}:deployIndex",
            headers=headers,
            json=deploy_body,
            timeout=60,
        )
        if dep_resp.status_code not in (200, 201):
            raise RuntimeError(
                f"Failed to deploy index ({dep_resp.status_code}): {dep_resp.text}"
            )
        dep_op = dep_resp.json().get("name", "")
        print(f"  Waiting for Vertex AI Index deployment LRO: {dep_op}")
        _RestLroHandle(dep_op, env.location, headers, creds=creds).result()

    return index_resource_name, endpoint_resource_name


def _resolve_namespace_filter_flag(
    env: EnvironmentSpec, catalog: dict[str, Any] | None
) -> bool:
    if env.enable_vector_namespace_filter is not None:
        return bool(env.enable_vector_namespace_filter)
    if not catalog:
        return False
    return any(
        bool(spec.allowed_tenants or spec.excluded_tenants)
        for spec in catalog.values()
    )


def _describe_cloud_function_url(env: EnvironmentSpec) -> str:
    proc = subprocess.run(
        [
            "gcloud",
            "functions",
            "describe",
            env.cloud_function_name,
            "--gen2",
            f"--region={env.location}",
            f"--project={env.project_id}",
            "--format=value(serviceConfig.uri)",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Provision end-to-end Vector Steering infrastructure on Google Cloud."
    )
    parser.add_argument(
        "--config", type=str, required=True, help="Path to vector_steering.yaml"
    )
    parser.add_argument(
        "--env",
        type=str,
        default="dev",
        help="Environment key in vector_steering.yaml (default: dev)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print provisioning steps without creating resources",
    )
    parser.add_argument(
        "--skip-function",
        action="store_true",
        help="Only provision GCS and Vertex AI Vector Search",
    )
    parser.add_argument(
        "--force-embed",
        action="store_true",
        help="Force regeneration of local embeddings JSONL before upload",
    )
    args = parser.parse_args()

    cfg = load_vector_steering_config(args.config)
    if args.env not in cfg.environments:
        raise ValueError(
            f"Environment '{args.env}' not found in {args.config}."
        )
    env = cfg.environments[args.env]
    env.validate_for_cloud_ops(require_index=False)

    catalog = (
        load_intents_catalog(cfg.intents_catalog_path)
        if os.path.exists(cfg.intents_catalog_path)
        else None
    )
    enable_ns_filter = _resolve_namespace_filter_flag(env, catalog)

    print(
        f"=== Vector Steering Provisioning Plan: {env.env_name} "
        f"({env.project_id} / {env.location}) ==="
    )

    corpus_rows = None
    if cfg.corpus_csv and os.path.exists(cfg.corpus_csv):
        with open(cfg.corpus_csv, encoding="utf-8") as csv_f:
            corpus_rows = max(0, sum(1 for _ in csv_f) - 1)
    nudges = advise_vector_configuration(cfg, args.env, corpus_size=corpus_rows)
    if nudges:
        print("\nProactive Vector DB & Embedding Optimization Nudges:")
        for n in nudges:
            print(f"  * {n}")

    print("\nStep 1: Enabling required Google Cloud APIs...")
    run_cmd(
        [
            "gcloud",
            "services",
            "enable",
            *REQUIRED_APIS,
            f"--project={env.project_id}",
        ],
        dry_run=args.dry_run,
    )

    print("\nStep 2: Provisioning GCS storage bucket...")
    ensure_bucket(env, dry_run=args.dry_run)

    active_folder = f"{env.gcs_prefix}/embeddings"
    gcs_delta_uri = f"gs://{env.bucket_name}/{active_folder}/"
    active_obj = f"{active_folder}/{os.path.basename(cfg.embeddings_jsonl)}"

    print("\nStep 3: Preparing and uploading vector embeddings...")
    if args.dry_run:
        print(
            f"  [DRY-RUN] Embed {cfg.corpus_csv} -> {cfg.embeddings_jsonl} -> "
            f"gs://{env.bucket_name}/{active_obj}"
        )
    else:
        creds = get_credentials(env.quota_project_id or env.project_id)
        if _should_regenerate_embeddings(cfg, force=args.force_embed):
            generate_embeddings_jsonl(
                csv_path=cfg.corpus_csv,
                out_jsonl_path=cfg.embeddings_jsonl,
                project_id=env.project_id,
                location=env.location,
                creds=creds,
                model_name=cfg.embedding_model,
                task_type=cfg.embedding_task_type,
                output_dimensionality=cfg.embedding_dimensions,
                normalize_l2=cfg.embedding_normalize_l2,
                batch_size=cfg.embedding_batch_size,
                catalog=catalog,
            )
        validate_embeddings_jsonl(cfg.embeddings_jsonl)
        token = get_access_token(creds)
        upload_gcs_resumable(
            env.bucket_name, active_obj, cfg.embeddings_jsonl, token
        )

    print("\nStep 4: Provisioning Vertex AI Vector Search Index & Endpoint...")
    if args.dry_run:
        print(
            f"  [DRY-RUN] Create {env.index_algorithm} Index "
            f"'{env.index_display_name}' from {gcs_delta_uri}"
        )
        print(
            f"  [DRY-RUN] Create IndexEndpoint '{env.endpoint_display_name}' "
            f"and deploy '{env.deployed_index_id}'"
        )
        endpoint_resource_name = "<GENERATED_INDEX_ENDPOINT_RESOURCE_NAME>"
        index_resource_name = "<GENERATED_INDEX_RESOURCE_NAME>"
    else:
        creds = get_credentials(env.quota_project_id or env.project_id)
        (
            index_resource_name,
            endpoint_resource_name,
        ) = _provision_vertex_index_and_endpoint_rest(
            cfg, env, gcs_delta_uri, creds
        )

    cloud_function_url = ""
    if not args.skip_function:
        print(
            "\nStep 5: Deploying authenticated Gen2 Cloud Function middleware..."
        )
        cf_source = str(RESOURCES_DIR / "cloud_function")
        env_vars = (
            f"PROJECT_ID={env.project_id},"
            f"LOCATION={env.location},"
            f"INDEX_ENDPOINT_ID={endpoint_resource_name},"
            f"DEPLOYED_INDEX_ID={env.deployed_index_id},"
            f"EMBEDDING_MODEL={cfg.embedding_model},"
            f"EMBEDDING_TASK_TYPE={cfg.embedding_task_type},"
            f"OUTPUT_DIMENSIONALITY={cfg.embedding_dimensions},"
            f"NORMALIZE_L2={str(cfg.embedding_normalize_l2).lower()},"
            f"DISTANCE_MEASURE_TYPE={env.distance_measure_type},"
            f"SIMILARITY_THRESHOLD={cfg.similarity_threshold},"
            f"DISAMBIGUATION_DELTA={cfg.disambiguation_delta},"
            f"SECONDARY_MATCH_FLOOR_OFFSET={cfg.secondary_match_floor_offset},"
            f"NUM_NEIGHBORS={cfg.top_k_neighbors},"
            f"MAX_TOP_MATCHES={cfg.max_candidates},"
            f"ENABLE_VECTOR_NAMESPACE_FILTER={str(enable_ns_filter).lower()}"
        )
        deploy_cmd = [
            "gcloud",
            "functions",
            "deploy",
            env.cloud_function_name,
            "--gen2",
            "--runtime=python311",
            "--trigger-http",
            f"--source={cf_source}",
            "--entry-point=classify_intent",
            f"--region={env.location}",
            f"--project={env.project_id}",
            f"--memory={env.function_memory}",
            f"--set-env-vars={env_vars}",
            f"--ingress-settings={env.ingress_settings}",
            "--no-allow-unauthenticated",
        ]
        if env.service_account:
            deploy_cmd.append(f"--service-account={env.service_account}")
        run_cmd(deploy_cmd, dry_run=args.dry_run)

        if env.agent_invoker_service_account:
            run_cmd(
                [
                    "gcloud",
                    "run",
                    "services",
                    "add-iam-policy-binding",
                    env.cloud_function_name,
                    f"--region={env.location}",
                    f"--project={env.project_id}",
                    f"--member=serviceAccount:{env.agent_invoker_service_account}",
                    "--role=roles/run.invoker",
                ],
                dry_run=args.dry_run,
            )

        cloud_function_url = (
            "<GENERATED_CLOUD_FUNCTION_URL>"
            if args.dry_run
            else _describe_cloud_function_url(env)
        )

    print("\n=== Vector Steering Provisioning Summary ===")
    print(f"  Environment         : {env.env_name}")
    print(f"  Index Resource Name : {index_resource_name}")
    print(f"  Index Endpoint      : {endpoint_resource_name}")
    print(f"  Deployed Index ID   : {env.deployed_index_id}")
    print(f"  Namespace Filter    : {str(enable_ns_filter).lower()}")
    if cloud_function_url:
        print(f"  Cloud Function URL  : {cloud_function_url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
