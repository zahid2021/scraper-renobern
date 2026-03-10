import os
import sys
import time
import re
import uuid
import requests
import scrapy
from dotenv import load_dotenv

load_dotenv()

current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(current_dir)
sys.path.insert(0, project_root)

from utils import generate, parse_llm_response
from model import connect_to_mysql, insert_job, get_all_job_links

JOBS_URL = "https://www.renobern.ch/jobs-fuer-handwerker/"
COMPANY_NAME = "Renovation-Bern AG"
JOB_SOURCE = "renobern"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"
}


def scrape_jobs():
    jobs = []
    try:
        r = requests.get(JOBS_URL, headers=HEADERS, timeout=15)
        s = scrapy.Selector(text=r.text)
        in_jobs_section = False
        current_job = None
        current_desc_lines = []

        for el in s.css("h1,h2,h3,h4,h5,p,li,strong,em"):
            tag = el.root.tag
            t = " ".join(el.css("::text").getall()).strip()
            if not t:
                continue
            if "Current job openings" in t or "Aktuelle Stellenausschreibungen" in t:
                in_jobs_section = True
                continue
            if not in_jobs_section:
                continue
            if "Interested?" in t or "Interesse geweckt" in t or "Contact:" in t or "Ansprechpartner" in t:
                if current_job:
                    jobs.append({"title": current_job, "description": "\n".join(current_desc_lines).strip(), "job_link": JOBS_URL})
                break
            if tag in ["strong"] and (
                "m/f/d" in t or "m/w/d" in t or "m/w" in t or
                "Staff" in t or "Mitarbeiter" in t or
                "Reinigung" in t.lower() or "(in)" in t.lower()
            ):
                if current_job:
                    jobs.append({"title": current_job, "description": "\n".join(current_desc_lines).strip(), "job_link": JOBS_URL})
                current_job = t
                current_desc_lines = []
                continue
            if current_job and tag in ["p", "li", "strong"]:
                skip_kw = ["Renovation-Bern AG", "Selina Moccia", "www.renobern.ch", "bewerbung@renobern.ch", "keine Stelle", "not a suitable"]
                if any(kw in t for kw in skip_kw):
                    continue
                current_desc_lines.append(t)

        if current_job and current_desc_lines:
            jobs.append({"title": current_job, "description": "\n".join(current_desc_lines).strip(), "job_link": JOBS_URL})

    except Exception as e:
        print("Scrape error: " + str(e))

    # Deduplicate
    seen_titles = set()
    unique_jobs = []
    for j in jobs:
        if j["title"] not in seen_titles:
            seen_titles.add(j["title"])
            unique_jobs.append(j)
    return unique_jobs


def call_llm_with_retry(llm_input):
    for attempt in range(3):
        try:
            resp = generate(llm_input)
            return parse_llm_response(resp)
        except Exception as e:
            err = str(e)
            print("LLM error (attempt " + str(attempt+1) + "): " + err[:100])
            if "429" in err or "RESOURCE_EXHAUSTED" in err:
                match = re.search(r"retryDelay.*?(\d+)s", err)
                wait = int(match.group(1)) + 5 if match else 60
                print("Quota exceeded. Waiting " + str(wait) + "s...")
                time.sleep(wait)
            else:
                print("LLM failed after retries. Stopping script.")
                sys.exit(1)
    print("LLM failed after 3 retries. Stopping script.")
    sys.exit(1)


def build_parsed_data(row):
    return {
        "summary": row["summary"],
        "company": {
            "name": row["company_name"],
            "industry": row["company_industry"],
            "company_type": row["company_type"],
            "company_size": row["company_size"]
        },
        "category": {
            "main_category": row["main_category"],
            "sub_category": row["sub_category"]
        },
        "location": {
            "country": row["country"],
            "state": row["state"],
            "city": row["city"],
            "postal_code": row["postal_code"]
        },
        "seniority_level": row["seniority_level"],
        "experience_min_years": row["experience_min_years"],
        "experience_max_years": row["experience_max_years"],
        "employment_type": row["employment_type"],
        "workload_min": row["workload_min"],
        "workload_max": row["workload_max"],
        "remote_type": row["remote_type"],
        "management_responsibility": row["management_responsibility"],
        "home_office_possible": row["home_office_possible"],
        "education_level": row["education_level"],
        "published_at": row["published_at"] or None,
    }


def make_row(job_id, job, parsed):
    p = parsed if parsed else {}
    c = p.get("company", {}) if p else {}
    cat = p.get("category", {}) if p else {}
    loc = p.get("location", {}) if p else {}

    if not p.get("employment_type"):
        p["employment_type"] = "part-time"
    if not p.get("workload_min") or p.get("workload_min") == 0:
        p["workload_min"] = 20
    if not p.get("workload_max") or p.get("workload_max") == 0:
        p["workload_max"] = 20
    if not p.get("summary"):
        p["summary"] = "Cleaning staff for building maintenance in Bern, 20% workload, Monday to Saturday."
    if not c.get("industry"):
        c["industry"] = "Cleaning & Facility Management"
    if not cat.get("main_category"):
        cat["main_category"] = "Handwerk"
    if not cat.get("sub_category"):
        cat["sub_category"] = "Reinigung"

    return {
        "job_external_id": job_id,
        "title": job["title"],
        "job_link": job["job_link"],
        "job_source": JOB_SOURCE,
        "description": job["description"][:1000],
        "summary": p.get("summary", ""),
        "company_name": COMPANY_NAME,
        "company_industry": c.get("industry", "Cleaning & Facility Management"),
        "company_type": "employer",
        "company_size": c.get("company_size", "small"),
        "main_category": cat.get("main_category", ""),
        "sub_category": cat.get("sub_category", ""),
        "country": "CH",
        "state": "Bern",
        "city": loc.get("city") or "Bern",
        "postal_code": loc.get("postal_code", "3008"),
        "seniority_level": p.get("seniority_level", "unknown"),
        "experience_min_years": p.get("experience_min_years", 0),
        "experience_max_years": p.get("experience_max_years", 0),
        "employment_type": p.get("employment_type", "unknown"),
        "workload_min": p.get("workload_min", 0),
        "workload_max": p.get("workload_max", 0),
        "remote_type": p.get("remote_type", "on-site"),
        "management_responsibility": p.get("management_responsibility", False),
        "home_office_possible": p.get("home_office_possible", False),
        "education_level": p.get("education_level", ""),
        "published_at": p.get("published_at", ""),
    }


def main():
    print("=" * 60)
    print("RENOBERN SCRAPER")
    print("=" * 60)

    conn = connect_to_mysql()
    if not conn:
        print("Failed to connect to database. Exiting.")
        return

    done_job_links = get_all_job_links(conn)
    print("Already processed jobs: " + str(len(done_job_links)))

    jobs = scrape_jobs()
    print("Jobs found: " + str(len(jobs)))

    if not jobs:
        print("No jobs found.")
        return

    processed = 0

    for idx, job in enumerate(jobs):
        print("\n[" + str(idx+1) + "] " + job["title"])

        if job["job_link"] in done_job_links:
            print("  Already processed - skipping")
            continue

        print("  Parsing LLM...")
        llm_input = job["title"] + "\n" + job["description"]
        parsed = call_llm_with_retry(llm_input)
        if not parsed:
            parsed = {}

        job_id = str(uuid.uuid5(uuid.NAMESPACE_URL, job["job_link"] + job["title"]))
        row = make_row(job_id, job, parsed)

        insert_job(conn, row["job_external_id"], row["title"], row["job_link"],
                   row["job_source"], row["description"], build_parsed_data(row))
        processed += 1
        print("  Saved!")
        time.sleep(2)

    conn.close()
    print("\n" + "=" * 60)
    print("Total processed: " + str(processed))
    print("=" * 60)


if __name__ == "__main__":
    main()
