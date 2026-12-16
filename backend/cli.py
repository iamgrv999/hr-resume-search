"""Command line tools.

  python -m backend.cli ingest data/samples           # queue + process every PDF/DOCX (overnight-friendly)
  python -m backend.cli ingest data/samples --no-llm  # rules only, fast
  python -m backend.cli ingest cvs/staff --category employee  # PMC (in-house) employees; default: candidate
  python -m backend.cli process                       # finish whatever is queued
  python -m backend.cli reprocess                     # re-extract everything (e.g. after changing the model)
  python -m backend.cli search "hr in consumer sector, 8+ years"
  python -m backend.cli evaluate data/eval_queries.yaml  # hit@5 on hand-labelled queries
  python -m backend.cli status
  python -m backend.cli set-section data/samples employee   # move CVs already in the pool (matched by file content)
  python -m backend.cli user pankhuri --role hr --name "Pankhuri"  # add a user or reset a password (asks for it)
"""

import argparse
import json
import logging
import sys
import time
from pathlib import Path

from backend import database, llm


def _files(paths: list[str]) -> list[Path]:
    found = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            found.extend(sorted(p for p in path.rglob("*") if p.suffix.lower() in {".pdf", ".docx"}))
        elif path.is_file():
            found.append(path)
        else:
            print(f"Not found: {raw}", file=sys.stderr)
    return found


def _api_running() -> bool:
    import os
    from urllib.request import urlopen

    url = os.getenv("BACKEND_BASE_URL", "http://127.0.0.1:8000").rstrip("/") + "/health"
    try:
        with urlopen(url, timeout=1):
            return True
    except Exception:
        return False


def _process(use_llm: bool, force: bool = False) -> None:
    from backend.jobs import process_pending

    if not force and _api_running():
        print("The API is running and its worker will process the queue (one AI job at a time is fastest).\n"
              "Watch progress in the UI, or stop the API and re-run this command. Use --force to process here anyway.")
        return
    if use_llm and not llm.is_available():
        print(f"! {llm.status()['detail']}\n  Continuing with rule-based extraction only.")
        use_llm = False
    pending = database.status_counts().get("queued", 0)
    if not pending:
        print("Nothing queued.")
        return
    state = {"n": 0, "started": time.monotonic()}

    def progress(resume: dict) -> None:
        state["n"] += 1
        elapsed = time.monotonic() - state["started"]
        eta = elapsed / max(state["n"] - 1, 1) * (pending - state["n"] + 1) if state["n"] > 1 else 0
        print(f"[{state['n']}/{pending}] {resume['filename']}  (elapsed {elapsed / 60:.1f} min, eta {eta / 60:.1f} min)",
              flush=True)

    process_pending(use_llm=use_llm, progress=progress)
    counts = database.status_counts()
    print(f"Done. indexed={counts.get('indexed', 0)} failed={counts.get('failed', 0)}")
    for row in database.list_resumes(("failed",)):
        print(f"  FAILED {row['filename']}: {row['error']}")


def cmd_ingest(args) -> None:
    from backend.document_extraction import InvalidResumeError
    from backend.resume_service import DuplicateResumeError, ingest_content

    for path in _files(args.paths):
        try:
            result = ingest_content(path.name, path.read_bytes(), category=args.category)
            print(f"queued     {path.name}" + ("  (OCR)" if result["ocr_used"] else ""))
        except DuplicateResumeError:
            print(f"duplicate  {path.name}")
        except InvalidResumeError as error:
            print(f"rejected   {path.name}: {error}")
    _process(not args.no_llm, args.force)


def cmd_process(args) -> None:
    database.requeue_interrupted()
    _process(not args.no_llm, args.force)


def cmd_renormalize(_args) -> None:
    """Re-apply rules/taxonomy/validation to every indexed profile without calling the AI again."""
    from backend import taxonomy
    from backend.resume_service import renormalize_resume

    taxonomy.reload()
    rows = database.list_resumes(("indexed",))
    for row in rows:
        renormalize_resume(row["id"])
    print(f"Re-normalised {len(rows)} profiles.")


def cmd_reprocess(args) -> None:
    database.requeue_interrupted()
    print(f"Re-queued {database.queue_resumes()} resumes.")
    _process(not args.no_llm, args.force)


def cmd_search(args) -> None:
    from backend.query_parser import parse_query
    from backend.search import search

    parsed = parse_query(args.query, use_llm=not args.no_llm)
    print("Interpreted:", json.dumps(parsed.model_dump(exclude={"text"}), ensure_ascii=False, indent=1))
    result = search(parsed, top_k=args.top)
    print(f"\n{result['matched_filters']}/{result['total_profiles']} profiles passed filters; excluded: {result['excluded']}\n")
    for rank, item in enumerate(result["results"], start=1):
        card = item["candidate"]
        print(f"{rank:>2}. {item['score']:5.1f}  {card['name'] or card['filename']}  — {card['current_title'] or ''}")
        for reason in item["reasons"]:
            mark = {True: "+", False: "-", None: "?"}[reason["ok"]]
            print(f"       {mark} {reason['text']}")


def cmd_evaluate(args) -> None:
    """hit@5 / recall@10 for hand-labelled queries (see data/eval_queries.example.yaml)."""
    import yaml

    from backend.query_parser import parse_query
    from backend.search import search

    with open(args.file, encoding="utf-8") as handle:
        cases = yaml.safe_load(handle) or []
    hits, recalls, wrong = [], [], 0
    for case in cases:
        expected = set(case.get("expected") or [])
        not_expected = set(case.get("not_expected") or [])
        parsed = parse_query(case["query"], use_llm=not args.no_llm)
        ranked = [item["candidate"]["filename"] for item in search(parsed, top_k=10)["results"]]
        hit = bool(expected & set(ranked[:5]))
        recall = len(expected & set(ranked)) / len(expected) if expected else 1.0
        false_positives = not_expected & set(ranked[:5])
        wrong += len(false_positives)
        hits.append(hit)
        recalls.append(recall)
        print(f"{'HIT ' if hit else 'MISS'} recall@10={recall:.2f} wrong@5={len(false_positives)}  {case['query']}")
        for name in expected - set(ranked):
            print(f"       missing: {name}")
        for name in false_positives:
            print(f"       should not appear: {name}")
    if cases:
        print(f"\nhit@5 = {sum(hits) / len(hits):.2f}   mean recall@10 = {sum(recalls) / len(recalls):.2f}   "
              f"wrong candidates in top 5 = {wrong}   ({len(cases)} queries)")
    if args.profiles:
        _evaluate_profiles(args.profiles)


def _evaluate_profiles(path: str) -> None:
    """Compare key extracted fields with hand-checked ground truth."""
    import yaml

    with open(path, encoding="utf-8") as handle:
        cases = yaml.safe_load(handle) or []
    by_file = {p["filename"]: p for p in database.all_indexed_profiles(with_hr_details=False)}
    passed = total = 0
    print("\nProfile field checks:")
    for case in cases:
        profile = by_file.get(case["file"])
        if not profile:
            print(f"  ?    {case['file']}: not indexed")
            continue
        problems = []
        if "location" in case and profile.get("location") != case["location"]:
            problems.append(f"location {profile.get('location')!r} != {case['location']!r}")
        if "total_exp" in case:
            low, high = case["total_exp"]
            value = profile.get("total_exp_years")
            if value is None or not low <= value <= high:
                problems.append(f"total_exp {value} not in [{low}, {high}]")
        if "min_jobs" in case and len(profile["experiences"]) < case["min_jobs"]:
            problems.append(f"{len(profile['experiences'])} jobs < {case['min_jobs']}")
        companies = {e.get("company") for e in profile["experiences"]}
        problems += [f"wrong employer {c!r}" for c in case.get("not_companies") or [] if c in companies]
        if "name" in case and profile.get("name") != case["name"]:
            problems.append(f"name {profile.get('name')!r} != {case['name']!r}")
        checks = sum(1 for key in ("location", "total_exp", "min_jobs", "not_companies", "name") if key in case)
        total += checks
        passed += checks - min(checks, len(problems))
        print(f"  {'OK  ' if not problems else 'FAIL'} {case['file']}" + (f": {'; '.join(problems)}" if problems else ""))
    if total:
        print(f"field checks passed: {passed}/{total}")


def cmd_status(_args) -> None:
    print("LLM:", llm.status())
    print("Resumes:", database.status_counts())


def cmd_set_section(args) -> None:
    """Move the CVs in a folder (matched by file content) to a section: employee = internal, candidate = external."""
    from hashlib import sha256

    moved = missing = 0
    for path in _files(args.paths):
        resume = database.get_resume_by_hash(sha256(path.read_bytes()).hexdigest())
        if resume:
            database.set_category(resume["id"], args.category)
            moved += 1
        else:
            missing += 1
            print(f"  not in the pool: {path.name}")
    print(f"moved {moved} CV(s) to {args.category}" + (f"; {missing} not found" if missing else ""))


def cmd_user(args) -> None:
    """Add a user, or change an existing user's role / password."""
    import getpass

    from backend import auth

    auth.initialize()
    password = args.password or getpass.getpass(f"Password for {args.username} (8+ characters): ")
    existing = {u["username"] for u in auth.list_users()}
    if args.username.lower() in existing:
        auth.update_user(args.username.lower(), role=args.role, name=args.name, password=password, active=True)
        print(f"updated {args.username}")
    else:
        auth.create_user(args.username, args.name or args.username, args.role or "viewer", password)
        print(f"added {args.username}")


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="python -m backend.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    ingest = sub.add_parser("ingest", help="queue files/folders and process them")
    ingest.add_argument("paths", nargs="+")
    ingest.add_argument("--no-llm", action="store_true")
    ingest.add_argument("--force", action="store_true", help="process even if the API is running")
    ingest.add_argument("--category", choices=database.CATEGORIES, default="candidate",
                        help="candidate = potential candidate, employee = PMC (in-house) employee")
    ingest.set_defaults(func=cmd_ingest)
    for name, func, help_text in (("process", cmd_process, "process queued resumes"),
                                  ("reprocess", cmd_reprocess, "re-extract all resumes")):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("--no-llm", action="store_true")
        command.add_argument("--force", action="store_true", help="process even if the API is running")
        command.set_defaults(func=func)
    search = sub.add_parser("search", help="run a search from the terminal")
    search.add_argument("query")
    search.add_argument("--no-llm", action="store_true")
    search.add_argument("--top", type=int, default=10)
    search.set_defaults(func=cmd_search)
    evaluate = sub.add_parser("evaluate", help="score search quality on labelled queries")
    evaluate.add_argument("file")
    evaluate.add_argument("--no-llm", action="store_true")
    evaluate.add_argument("--profiles", help="YAML with ground-truth profile fields (data/eval_profiles.yaml)")
    evaluate.set_defaults(func=cmd_evaluate)
    sub.add_parser("renormalize", help="re-apply rules/taxonomy to saved AI output (fast, no AI calls)").set_defaults(
        func=cmd_renormalize)
    sub.add_parser("status").set_defaults(func=cmd_status)
    section = sub.add_parser("set-section", help="move CVs already in the pool to internal (employee) or external")
    section.add_argument("paths", nargs="+")
    section.add_argument("category", choices=database.CATEGORIES)
    section.set_defaults(func=cmd_set_section)
    user = sub.add_parser("user", help="add a user or reset a password")
    user.add_argument("username")
    user.add_argument("--role", choices=("admin", "hr", "viewer"))
    user.add_argument("--name")
    user.add_argument("--password", help="omit to be asked (safer)")
    user.set_defaults(func=cmd_user)

    args = parser.parse_args()
    database.initialize_database()
    from backend.validation import recheck_all

    recheck_all()
    args.func(args)


if __name__ == "__main__":
    main()
