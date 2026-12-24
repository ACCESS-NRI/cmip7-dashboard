#!/usr/bin/env python3
"""
Check which experiments in experiment-config.json have been published to ESGF,
how many ensemble members are present, and (optionally) how much data volume
has been published (overall and per ensemble member).

Queries the ESGF CMIP7 STAC API (discovery.east.esgf.io, the backend behind
Metagrid's "East" node), filtered by institution_id, rather than relying on
the static `esgf_published` field in the config.

Every output mode runs the same queries per experiment:
  1. /aggregate  - variant_label counts (always)
  2. /items      - paged item/asset details (only with --with-size or --json,
                   and only for experiments that have something published)
Transient failures (connection errors, timeouts, 429/5xx) are retried with
exponential backoff.

Currently been running python check_esgf_published.py to check configuration,
and check_esgf_published.py --with-size to run the longer query to generate
PUBLISHED_GB field
"""

import argparse
import json
import sys
import time
from datetime import datetime, timezone

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

DEFAULT_CONFIG = "../../public/experiment-config.json"
DEFAULT_NODE = "https://discovery.east.esgf.io"
DEFAULT_COLLECTION = "CMIP7"
DEFAULT_INSTITUTION_ID = "ACCESS-Consortium"
REQUEST_DELAY = 0.2
TIMEOUT = 30
ITEMS_PAGE_LIMIT = 50
BYTES_PER_GB = 1_000_000_000
DEFAULT_RETRIES = 5
RETRY_BACKOFF = 1.0  # urllib3 2.x sleeps 0, 2, 4, 8, 16 s between successive retries
RETRY_STATUS_CODES = (429, 500, 502, 503, 504)


def normalize_config_published(esgf_published):
    """Mirror app/services/payuExperiments.ts::esgfPublishedDatasetCount."""
    if esgf_published is None:
        return 0
    return max(0, round(esgf_published))


def iter_lookup_targets(experiment_config):
    """
    Yield (display_name, esgf_experiment_id, expected_count, config_published_datasets) tuples.

    Both `ensembles` and `related_experiments` are local run-tracking labels for
    members of the SAME parent ESGF experiment_id (the top-level `name`) — neither
    represents a distinct ESGF experiment_id of its own.
    """
    for exp in experiment_config:
        name = exp["name"]
        config_published_datasets = normalize_config_published(
            exp.get("esgf_published_dataset_count")
        )
        members = exp.get("ensembles") or exp.get("related_experiments")
        expected = exp.get("expected_n_ensembles") or (len(members) if members else 1)
        yield name, name, expected, config_published_datasets


def build_cql2_filter(institution_id, experiment_id, include_retracted=False):
    """
    Return the CQL2-text filter selecting one institution's items for one experiment.

    Retracted items are excluded unless `include_retracted` is set. This single filter
    is shared by the /aggregate and /items queries so both see the same item set.
    """
    clauses = [
        f'"cmip7:institution_id"=\'{institution_id}\'',
        f'"cmip7:experiment_id"=\'{experiment_id}\'',
    ]
    if not include_retracted:
        clauses.append('"retracted"=false')
    return " AND ".join(clauses)


def make_session(max_retries=DEFAULT_RETRIES):
    """
    Return a requests.Session that retries GETs on connection errors, read errors and
    429/5xx responses with exponential backoff, honouring any Retry-After header.

    After `max_retries` attempts a connection/read failure raises (caught in
    EsgfClient._get_json); a still-failing status returns the final response.
    """
    retry = Retry(
        total=max_retries,
        connect=max_retries,
        read=max_retries,
        status=max_retries,
        backoff_factor=RETRY_BACKOFF,
        status_forcelist=RETRY_STATUS_CODES,
        allowed_methods=frozenset({"GET"}),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


class EsgfClient:
    """Thin wrapper holding the session and the query settings shared by every request."""

    def __init__(self, session, node, collection, institution_id, include_retracted=False, show_queries=False):
        """
        Args:
            session: requests.Session to send requests with (see make_session).
            node: STAC API base URL, e.g. https://discovery.east.esgf.io.
            collection: STAC collection id, e.g. CMIP7.
            institution_id: value matched against `cmip7:institution_id`.
            include_retracted: if False, items with `retracted=true` are filtered out.
            show_queries: if True, print every fully-resolved request URL to stderr.
        """
        self.session = session
        self.base_url = f"{node}/collections/{collection}"
        self.institution_id = institution_id
        self.include_retracted = include_retracted
        self.show_queries = show_queries

    def _filter_params(self, experiment_id):
        """Return the query-string params common to /aggregate and /items for `experiment_id`."""
        return {
            "filter-lang": "cql2-text",
            "filter": build_cql2_filter(self.institution_id, experiment_id, self.include_retracted),
        }

    def _get_json(self, url, params, experiment_id):
        """GET `url` and return the decoded JSON body, or None (after logging) on any failure."""
        if self.show_queries:
            prepared = requests.Request("GET", url, params=params).prepare()
            print(f"QUERY: {prepared.url}", file=sys.stderr)
        try:
            response = self.session.get(url, params=params, timeout=TIMEOUT)
        except requests.RequestException as exc:
            print(f"ERROR: ESGF request failed for experiment_id={experiment_id}: {exc}", file=sys.stderr)
            return None
        if not response.ok:
            print(
                f"ERROR: ESGF query failed for experiment_id={experiment_id}: "
                f"{response.status_code} {response.text}",
                file=sys.stderr,
            )
            return None
        try:
            return response.json()
        except ValueError as exc:
            print(f"ERROR: invalid JSON for experiment_id={experiment_id}: {exc}", file=sys.stderr)
            return None

    def variant_counts(self, experiment_id):
        """
        Return {variant_label: item_count}, or None on failure, via the STAC
        aggregation extension (GROUP BY + COUNT over already-filtered items — avoids
        paging through thousands of items just to count ensembles).
        """
        params = self._filter_params(experiment_id)
        params["aggregations"] = "cmip7_variant_label_frequency"
        data = self._get_json(f"{self.base_url}/aggregate", params, experiment_id)
        if data is None:
            return None
        aggregations = data.get("aggregations", [])
        if not aggregations:
            return {}
        return {b["key"]: b["frequency"] for b in aggregations[0].get("buckets", [])}

    def datasets(self, experiment_id):
        """
        Return one record per STAC item, or None if any page fails. The aggregate
        endpoint can't sum asset-level fields, so this pages through /items (following
        the `next` link) and inspects every item's assets directly.

        Each record has: dataset_id, variant_label ("unknown" if missing), variable_id,
        file_count, total_bytes_published (sum of unique asset sizes),
        properties_size_bytes (the item's own `size`, may be None) and assets.
        """
        records = []
        url = f"{self.base_url}/items"
        params = self._filter_params(experiment_id)
        params["limit"] = ITEMS_PAGE_LIMIT

        while url:
            data = self._get_json(url, params, experiment_id)
            if data is None:
                return None

            for feature in data.get("features", []):
                properties = feature.get("properties", {})
                assets = list_unique_assets(feature.get("assets", {}))
                records.append(
                    {
                        "dataset_id": feature.get("id"),
                        "variant_label": properties.get("cmip7:variant_label") or "unknown",
                        "variable_id": properties.get("cmip7:variable_id"),
                        "file_count": len(assets),
                        "total_bytes_published": sum(a["bytes"] for a in assets),
                        "properties_size_bytes": properties.get("size"),
                        "assets": assets,
                    }
                )

            url = next(
                (link["href"] for link in data.get("links", []) if link.get("rel") == "next"),
                None,
            )
            params = None  # the next link already encodes filter/limit/token
            if url:
                time.sleep(REQUEST_DELAY)

        return records


def list_unique_assets(assets):
    """
    Return [{name, bytes, checksum}] for assets with a `file:size`, skipping any asset
    whose `file:checksum` was already seen (the `alternate-assets` extension exposes the
    same bytes via multiple mirrors).
    """
    seen_checksums = set()
    rows = []
    for name, asset in assets.items():
        checksum = asset.get("file:checksum")
        if checksum is not None:
            if checksum in seen_checksums:
                continue
            seen_checksums.add(checksum)
        size = asset.get("file:size")
        if size is not None:
            rows.append({"name": name, "bytes": size, "checksum": checksum})
    return rows


def collect_results(client, experiment_config, fetch_datasets):
    """
    Run the identical query sequence for every experiment, independent of output format.

    Always queries /aggregate; also pages /items when `fetch_datasets` is set and the
    experiment has at least one published item. Returns one dict per experiment with
    keys: experiment, esgf_experiment_id, expected_ensembles, config_published_datasets,
    variant_counts ({label: item_count} or None on failure), datasets (list, or None if
    not fetched / failed) and query_failed.
    """
    results = []
    for display_name, experiment_id, expected, config_published_datasets in iter_lookup_targets(experiment_config):
        variant_counts = client.variant_counts(experiment_id)
        time.sleep(REQUEST_DELAY)

        datasets = None
        if fetch_datasets and variant_counts:
            datasets = client.datasets(experiment_id)
            time.sleep(REQUEST_DELAY)

        results.append(
            {
                "experiment": display_name,
                "esgf_experiment_id": experiment_id,
                "expected_ensembles": expected,
                "config_published_datasets": config_published_datasets,
                "variant_counts": variant_counts,
                "datasets": datasets,
                "query_failed": variant_counts is None
                or (fetch_datasets and bool(variant_counts) and datasets is None),
            }
        )
    return results


def size_by_variant(datasets):
    """Return {variant_label: (total_bytes, file_count)} summed over dataset records."""
    breakdown = {}
    for dataset in datasets:
        label = dataset["variant_label"]
        prev_bytes, prev_files = breakdown.get(label, (0, 0))
        breakdown[label] = (prev_bytes + dataset["total_bytes_published"], prev_files + dataset["file_count"])
    return breakdown


def summarize(rows):
    """Return dataset/file/byte/GB totals over report dataset rows."""
    total_bytes = sum(r["total_bytes_published"] for r in rows)
    return {
        "total_datasets_published": len(rows),
        "total_files_published": sum(r["file_count"] for r in rows),
        "total_bytes_published": total_bytes,
        "total_gb_published": total_bytes / BYTES_PER_GB,
    }


def build_report(results, detail_assets, source, institution_id, include_retracted):
    """
    Build the --json report from collect_results output.

    Structure: top-level query settings and totals, then per experiment -> per variant
    -> per dataset rows. Each variant also carries the item count from /aggregate so
    the paged /items results can be cross-checked against it. Comparison flags are
    None when the underlying values aren't available (failed query / missing size).
    """
    report_experiments = []
    for exp in results:
        aggregate_counts = exp["variant_counts"] or {}
        by_variant = {}
        for dataset in exp["datasets"] or []:
            by_variant.setdefault(dataset["variant_label"], []).append(dataset)

        variants = []
        for label in sorted(set(by_variant) | set(aggregate_counts)):
            rows = []
            for dataset in by_variant.get(label, []):
                properties_size = dataset["properties_size_bytes"]
                row = {
                    "dataset_id": dataset["dataset_id"],
                    "variable_id": dataset["variable_id"],
                    "file_count": dataset["file_count"],
                    "total_bytes_published": dataset["total_bytes_published"],
                    "properties_size_bytes": properties_size,
                    "size_matches_properties": (
                        None if properties_size is None else properties_size == dataset["total_bytes_published"]
                    ),
                }
                if detail_assets:
                    row["assets"] = dataset["assets"]
                rows.append(row)
            aggregate_count = aggregate_counts.get(label, 0)
            variants.append(
                {
                    "variant_label": label,
                    "aggregate_item_count": aggregate_count,
                    "items_match_aggregate": len(rows) == aggregate_count,
                    "totals": summarize(rows),
                    "datasets": rows,
                }
            )

        exp_totals = summarize([r for v in variants for r in v["datasets"]])
        exp_totals["total_ensembles_published"] = len(variants)
        published = None if exp["variant_counts"] is None else sum(aggregate_counts.values())
        report_experiments.append(
            {
                "experiment": exp["experiment"],
                "esgf_experiment_id": exp["esgf_experiment_id"],
                "expected_ensembles": exp["expected_ensembles"],
                "config_published_datasets": exp["config_published_datasets"],
                "aggregate_datasets_published": published,
                "datasets_match_config": None if published is None else published == exp["config_published_datasets"],
                "query_failed": exp["query_failed"],
                "totals": exp_totals,
                "variants": variants,
            }
        )

    totals = summarize([r for e in report_experiments for v in e["variants"] for r in v["datasets"]])
    totals["total_ensembles_published"] = sum(e["totals"]["total_ensembles_published"] for e in report_experiments)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "institution_id": institution_id,
        "include_retracted": include_retracted,
        "experiments_failed": sum(1 for e in report_experiments if e["query_failed"]),
        "totals": totals,
        "experiments": report_experiments,
    }


def print_table(results, with_size, verbose):
    """
    Print one row per experiment comparing /aggregate dataset counts against the
    config's esgf_published_dataset_count, plus optional size column and
    (with `verbose`) a per-variant breakdown.
    """
    header = f"{'experiment':35} {'expected':>8} {'config_pub':>10} {'esgf_variants':>13} {'esgf_datasets':>13} status"
    if with_size:
        header += f"  {'size_gb':>10}"
    print(header)
    print("-" * len(header))

    mismatches = 0
    total_published_datasets = 0
    total_size_bytes = 0
    for exp in results:
        variant_counts = exp["variant_counts"]
        config_published = exp["config_published_datasets"]

        if variant_counts is None:
            variants_str = datasets_str = "—"
            status = "QUERY FAILED"
        else:
            published = sum(variant_counts.values())
            total_published_datasets += published
            variants_str, datasets_str = str(len(variant_counts)), str(published)
            if published == config_published:
                status = "match"
            else:
                status = "MISMATCH"
                mismatches += 1

        breakdown = size_by_variant(exp["datasets"]) if exp["datasets"] is not None else None

        line = (
            f"{exp['experiment']:35} {exp['expected_ensembles']:>8} {config_published:>10} "
            f"{variants_str:>13} {datasets_str:>13} {status}"
        )
        if with_size:
            if breakdown is not None:
                experiment_bytes = sum(total for total, _ in breakdown.values())
                total_size_bytes += experiment_bytes
                line += f"  {experiment_bytes / BYTES_PER_GB:>10.2f}"
            elif variant_counts == {}:
                line += f"  {0:>10.2f}"
            else:
                line += f"  {'—':>10}"
        print(line)

        if verbose and variant_counts:
            for label, frequency in sorted(variant_counts.items()):
                extra = ""
                if breakdown and label in breakdown:
                    label_bytes, label_files = breakdown[label]
                    extra = f", {label_files} files, {label_bytes / BYTES_PER_GB:.2f} GB"
                print(f"    -> {label} ({frequency} items{extra})")

    print("-" * len(header))
    summary = (
        f"{len(results)} experiments checked, {total_published_datasets} ESGF published datasets, "
        f"{mismatches} mismatched vs config"
    )
    if with_size:
        summary += f", {total_size_bytes / BYTES_PER_GB:.2f} GB total published"
    print(summary)


def main():
    """Parse arguments, query ESGF for every configured experiment and print the result.

    Exits with status 1 if any experiment's query failed after retries.
    """
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=DEFAULT_CONFIG, help="Path to experiment-config.json")
    parser.add_argument("--node", default=DEFAULT_NODE, help="ESGF STAC API base URL")
    parser.add_argument("--collection", default=DEFAULT_COLLECTION, help="STAC collection id")
    parser.add_argument("--institution-id", default=DEFAULT_INSTITUTION_ID)
    parser.add_argument("--verbose", action="store_true", help="List variant labels (and sizes) found")
    parser.add_argument(
        "--with-size",
        action="store_true",
        help="Also compute published data volume (GB), per experiment and per ensemble "
        "member. Much slower: pages through every item's assets.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output a JSON report with byte totals per experiment, variant and dataset, "
        "instead of the table. Implies --with-size.",
    )
    parser.add_argument(
        "--detail",
        choices=["assets"],
        help="With --json, include per-asset bytes and checksums for every dataset.",
    )
    parser.add_argument(
        "--include-retracted",
        action="store_true",
        help="Include datasets flagged as retracted (excluded by default).",
    )
    parser.add_argument(
        "--show-queries",
        action="store_true",
        help="Print the fully-resolved STAC query URL for every request, to stderr.",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=DEFAULT_RETRIES,
        help=f"Retries per request on connection errors / 429 / 5xx (default: {DEFAULT_RETRIES}).",
    )
    args = parser.parse_args()

    if args.detail and not args.json:
        parser.error("--detail requires --json")

    with open(args.config) as f:
        experiment_config = json.load(f)

    client = EsgfClient(
        make_session(args.retries),
        args.node,
        args.collection,
        args.institution_id,
        include_retracted=args.include_retracted,
        show_queries=args.show_queries,
    )
    results = collect_results(client, experiment_config, fetch_datasets=args.with_size or args.json)

    if args.json:
        source = f"{args.node}/collections/{args.collection}"
        report = build_report(
            results, args.detail == "assets", source, args.institution_id, args.include_retracted
        )
        print(json.dumps(report, indent=2))
    else:
        print_table(results, args.with_size, args.verbose)

    if any(r["query_failed"] for r in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
