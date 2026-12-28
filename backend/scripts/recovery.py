"""Read-only PostgreSQL restore checks and an explicit staging API traffic switch."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

import psycopg
from psycopg import sql
from psycopg.rows import tuple_row


SCHEMA = (
    """SELECT table_name, row_number() OVER (PARTITION BY table_name ORDER BY ordinal_position),
              column_name, udt_name, is_nullable,
              column_default, character_maximum_length, numeric_precision, numeric_scale,
              is_identity, identity_generation, generation_expression
       FROM information_schema.columns WHERE table_schema='public' ORDER BY 1,2""",
    """SELECT tablename,indexname,indexdef FROM pg_indexes
       WHERE schemaname='public' ORDER BY 1,2""",
    """SELECT conrelid::regclass::text,conname,pg_get_constraintdef(oid)
       FROM pg_constraint WHERE connamespace='public'::regnamespace ORDER BY 1,2""",
    """SELECT sequencename,data_type,start_value,min_value,max_value,increment_by,cycle,cache_size
       FROM pg_sequences WHERE schemaname='public' ORDER BY 1""",
    """SELECT viewname,definition FROM pg_views WHERE schemaname='public' ORDER BY 1""",
)
JOBS = ("crawl-even", "digest-odd", "pending-recovery", "recovery")
QUEUES = ("crawl", "crawl-browser", "notification", "discovery")
REQUIRED = {"users", "django_session", "subscriptions", "blueprints", "jobs",
            "notification_digests", "notification_digest_jobs", "schedule_triggers"}


def _normalize_check(definition):
    # pg_restore moves the text[] cast on varchar literal lists onto each
    # element. Normalize only this exact form, preserving values and order.
    literal = r"'[a-zA-Z0-9_-]+'::character varying"
    pattern = rf"\(ARRAY\[({literal}(?:, {literal})*)\]\)::text\[\]"
    def cast_elements(match):
        return "ARRAY[" + ", ".join(f"({item})::text" for item in match[1].split(", ")) + "]"
    return re.sub(pattern, cast_elements, definition)


def snapshot(conn):
    """Fingerprint the public application schema and rows without exporting their values.

    Call on a fresh connection with writers quiesced, including sequence users.
    """
    with conn.transaction(), conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cur.execute("SET LOCAL TIME ZONE 'UTC'")
        cur.execute("SET LOCAL search_path TO pg_catalog, public")
        cur.execute("SET LOCAL row_security = off")
        schema = [cur.execute(query).fetchall() for query in SCHEMA]
        schema[2] = [(table, name, _normalize_check(ddl)) for table, name, ddl in schema[2]]
        result = {"schema": hashlib.sha256(json.dumps(schema).encode()).hexdigest()}
        for (name,) in cur.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1"
        ).fetchall():
            digest = hashlib.sha256()
            count = 0
            # Sort fixed-size row digests so physical restore order does not matter.
            query = sql.SQL("""SELECT sha256(convert_to(to_jsonb(t)::text,'UTF8'))
                              FROM public.{} AS t ORDER BY 1""").format(sql.Identifier(name))
            with conn.cursor(name="recovery_rows", row_factory=tuple_row) as rows:
                rows.execute(query)
                for (value,) in rows:
                    digest.update(value)
                    count += 1
            result[name] = [count, digest.hexdigest()]
        for name, *_ in schema[3]:
            query = sql.SQL("SELECT last_value,is_called FROM public.{}").format(sql.Identifier(name))
            result["sequence:" + name] = list(cur.execute(query).fetchone())
        return result


def differences(source, restored):
    return sorted(k for k in source.keys() | restored.keys() if source.get(k) != restored.get(k))


def switch_revision(run, service, revision, drift):
    """Fail closed. The operator pauses producers and drains workers before calling."""
    if service != "v6-stg-api" or not re.fullmatch(r"v6-stg-api-[a-z0-9-]+", revision):
        raise ValueError("Expected a staging API revision")
    if drift:
        raise RuntimeError("Restore mismatch in " + ", ".join(drift))
    for job in JOBS:
        if run("scheduler", "jobs", "describe", "v6-stg-" + job, "--format=value(state)") != "PAUSED":
            raise RuntimeError("Scheduler job is not paused: " + job)
    for queue in QUEUES:
        name = "v6-staging-" + queue
        if run("tasks", "queues", "describe", name, "--format=value(state)") != "PAUSED":
            raise RuntimeError("Queue is not paused: " + name)
        if run("tasks", "list", "--queue=" + name, "--limit=1", "--format=value(name)"):
            raise RuntimeError("Queue has outstanding work: " + name)
    run("run", "services", "update-traffic", service, "--to-revisions=" + revision + "=100")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("capture", "compare"):
        commands.add_parser(action).add_argument("manifest", type=Path)
    switch = commands.add_parser("switch")
    for arg in ("project", "region", "revision"):
        switch.add_argument(arg)
    switch.add_argument("pairs", nargs="+", metavar="SERVICE=MANIFEST")
    args = parser.parse_args()
    if args.action != "switch":
        with psycopg.connect(service=os.environ["PGSERVICE"]) as conn:
            current = snapshot(conn)
        if args.action == "capture":
            with args.manifest.open("x") as output:
                json.dump(current, output, sort_keys=True)
        else:
            drift = differences(json.loads(args.manifest.read_text()), current)
            if drift:
                raise SystemExit("Restore mismatch in " + ", ".join(drift))
            print("Restore matches the source manifest.")
        return

    drift = []
    tables = set()
    for pair in args.pairs:
        service, manifest = pair.split("=", 1)
        with psycopg.connect(service=service) as conn:
            current = snapshot(conn)
        tables.update(current)
        drift.extend(differences(json.loads(Path(manifest).read_text()), current))
    drift.extend(sorted(REQUIRED - tables))

    def run(*command):
        location = "--region=" if command[0] == "run" else "--location="
        return subprocess.check_output(
            ["gcloud", "--quiet", "--project=" + args.project, *command, location + args.region],
            text=True,
        ).strip()

    switch_revision(run, "v6-stg-api", args.revision, drift)


if __name__ == "__main__":
    main()
