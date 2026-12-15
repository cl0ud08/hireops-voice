"""Generate synthetic resumes (PDF) and job descriptions for local development and evals.

Everything here is fictional. Emails use reserved example.* domains (RFC 2606); names, phone
numbers and companies are generated. Output goes to a git-ignored folder (default: data/).

Deterministic: the same --seed produces byte-identical files.

    uv run --project backend python backend/scripts/generate_synthetic_data.py --out data --seed 42

Output:
    jds/jd_XX_<slug>.json   request bodies for POST /jobs
    resumes/resume_XX.pdf   candidate resumes in four layouts
    bad/*.pdf               files that must fail (API rejection or dead-lettering)
    manifest.json           the facts each resume was generated from (for parse checks)
"""

import argparse
import json
import random
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path

from faker import Faker
from reportlab import rl_config
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    FrameBreak,
    PageTemplate,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

LAYOUTS = ("classic", "two_column", "table", "minimal")
CURRENT_YEAR = 2026

FIRST_NAMES = [
    "Aarav", "Aditi", "Akash", "Ananya", "Arjun", "Bhavna", "Deepak", "Divya", "Gaurav", "Harini",
    "Ishaan", "Jyoti", "Karthik", "Kavya", "Manish", "Meera", "Nikhil", "Pooja", "Pranav", "Priya",
    "Rahul", "Riya", "Rohan", "Sakshi", "Sanjay", "Shreya", "Siddharth", "Sneha", "Suresh", "Tanvi",
    "Varun", "Vidya", "Vikram", "Yash", "Zoya", "Farhan", "Gurpreet", "Lakshmi", "Naveen", "Anjali",
]  # fmt: skip
LAST_NAMES = [
    "Sharma", "Iyer", "Reddy", "Patel", "Nair", "Gupta", "Menon", "Das", "Kulkarni", "Singh",
    "Banerjee", "Rao", "Joshi", "Pillai", "Mehta", "Chatterjee", "Krishnan", "Desai", "Verma",
    "Shetty", "Bose", "Naidu", "Kapoor", "Hegde", "Mukherjee", "Agarwal", "Kaur", "Khan", "Mishra",
    "Subramanian",
]  # fmt: skip
CITIES = [
    "Bengaluru", "Pune", "Hyderabad", "Chennai", "Mumbai", "Gurugram", "Noida", "Kolkata",
    "Ahmedabad", "Kochi", "Jaipur", "Indore", "Coimbatore", "Chandigarh", "Thiruvananthapuram",
]  # fmt: skip
DEGREES = {
    "tech": ["B.Tech, Computer Science", "B.E., Information Technology", "M.Tech, Software Systems",
             "MCA", "B.Sc, Computer Science"],
    "data": ["B.Sc, Statistics", "M.Sc, Mathematics", "B.Tech, Computer Science", "MBA, Analytics"],
    "business": ["BBA", "MBA, Marketing", "B.Com", "BA, English"],
}  # fmt: skip
INSTITUTE_FORMS = ["{city} Institute of Technology", "College of Engineering, {city}",
                   "{city} University", "Institute of Management Studies, {city}"]  # fmt: skip
LANGUAGES = ["English", "Hindi", "Tamil", "Telugu", "Kannada", "Malayalam", "Marathi", "Bengali"]
COMPANY_SUFFIXES = ["Technologies Pvt Ltd", "Infotech", "Solutions", "Systems Pvt Ltd", "Labs"]


@dataclass(frozen=True)
class Role:
    slug: str
    title: str
    family: str  # key into DEGREES
    titles: list[str]  # job titles a candidate in this track might hold, junior -> senior
    core_skills: list[str]  # must-have skills
    extra_skills: list[str]  # nice-to-have skills
    other_skills: list[str]  # adjacent skills that do not match the JD
    duties: list[str]
    jd_text: str
    screening_questions: list[str]


ROLES = [
    Role(
        slug="backend_python",
        title="Backend Engineer (Python)",
        family="tech",
        titles=["Software Engineer", "Backend Developer", "Senior Software Engineer"],
        core_skills=["Python", "FastAPI", "PostgreSQL", "REST APIs", "Docker"],
        extra_skills=["AWS", "Redis", "RabbitMQ", "Kubernetes"],
        other_skills=["Java", "Spring Boot", "MySQL", "PHP", "Laravel"],
        duties=[
            "Built REST APIs serving {n} lakh requests per day",
            "Designed PostgreSQL schemas and optimised slow queries by {p}%",
            "Containerised services with Docker and set up CI pipelines",
            "Introduced background job processing for report generation",
            "Mentored {k} junior developers and led code reviews",
        ],
        jd_text=(
            "We are hiring a Backend Engineer to build and scale the APIs behind our hiring "
            "platform. You will design services in Python, own PostgreSQL data models, and run "
            "workloads in containers on AWS. Experience with queues and caching is a plus."
        ),
        screening_questions=[
            "Describe an API you designed end to end. What trade-offs did you make?",
            "How have you diagnosed and fixed a slow PostgreSQL query?",
            "What is your notice period and expected CTC?",
        ],
    ),
    Role(
        slug="data_analyst",
        title="Data Analyst",
        family="data",
        titles=["Data Analyst", "Business Analyst", "Senior Data Analyst"],
        core_skills=["SQL", "Excel", "Power BI", "Python", "Statistics"],
        extra_skills=["Tableau", "Pandas", "A/B Testing", "Google Analytics"],
        other_skills=["SAP", "Tally", "R", "SAS"],
        duties=[
            "Built Power BI dashboards used by {k} business teams",
            "Automated weekly reporting in Python, saving {n} hours a month",
            "Analysed funnel data and identified a {p}% drop-off fix",
            "Wrote SQL models for revenue and retention metrics",
            "Ran A/B tests and presented results to leadership",
        ],
        jd_text=(
            "We need a Data Analyst to turn product and sales data into decisions. You will write "
            "SQL, build dashboards in Power BI, and present insights to business teams."
        ),
        screening_questions=[
            "Walk us through a dashboard you built and who used it.",
            "How do you check that a metric you report is correct?",
            "What is your notice period?",
        ],
    ),
    Role(
        slug="devops",
        title="DevOps Engineer",
        family="tech",
        titles=["DevOps Engineer", "Site Reliability Engineer", "Cloud Engineer"],
        core_skills=["AWS", "Terraform", "Kubernetes", "Linux", "CI/CD"],
        extra_skills=["Prometheus", "Grafana", "Ansible", "Python"],
        other_skills=["Azure", "Windows Server", "VMware", "Jenkins"],
        duties=[
            "Migrated {k} services to Kubernetes on AWS EKS",
            "Wrote Terraform modules for networking and databases",
            "Cut deployment time by {p}% with GitHub Actions pipelines",
            "Set up Prometheus and Grafana alerting for production",
            "Handled on-call incidents and wrote post-mortems",
        ],
        jd_text=(
            "Join us as a DevOps Engineer to run our cloud infrastructure on AWS. You will manage "
            "Kubernetes clusters, write infrastructure as code with Terraform, and keep CI/CD fast."
        ),
        screening_questions=[
            "Describe a production incident you handled. What changed afterwards?",
            "How do you structure Terraform for multiple environments?",
            "Are you comfortable with an on-call rotation?",
        ],
    ),
    Role(
        slug="frontend_react",
        title="Frontend Engineer (React)",
        family="tech",
        titles=["Frontend Developer", "UI Engineer", "Senior Frontend Engineer"],
        core_skills=["React", "TypeScript", "JavaScript", "HTML", "CSS"],
        extra_skills=["Next.js", "Tailwind CSS", "Jest", "Accessibility"],
        other_skills=["Angular", "jQuery", "Flutter", "Bootstrap"],
        duties=[
            "Built React components used across {k} product screens",
            "Migrated a legacy JavaScript codebase to TypeScript",
            "Improved page load time by {p}% through code splitting",
            "Wrote unit tests with Jest and React Testing Library",
            "Worked with designers to ship an accessible design system",
        ],
        jd_text=(
            "We are looking for a Frontend Engineer to build our recruiter dashboard in React and "
            "TypeScript. You care about performance, accessibility and clean component design."
        ),
        screening_questions=[
            "Tell us about a performance problem you fixed in a React app.",
            "How do you make a component accessible?",
            "What is your notice period?",
        ],
    ),
    Role(
        slug="customer_success",
        title="Customer Success Manager",
        family="business",
        titles=["Customer Success Executive", "Account Manager", "Customer Success Manager"],
        core_skills=["Client Onboarding", "Account Management", "CRM", "Communication",
                     "Renewals"],
        extra_skills=["Salesforce", "HubSpot", "SaaS", "Upselling"],
        other_skills=["Cold Calling", "Retail Sales", "Event Management", "Data Entry"],
        duties=[
            "Managed a portfolio of {k} enterprise accounts",
            "Improved renewal rate by {p}% through quarterly business reviews",
            "Onboarded new clients and ran product training sessions",
            "Tracked account health and escalations in the CRM",
            "Identified upsell opportunities worth Rs {n} lakh",
        ],
        jd_text=(
            "We are hiring a Customer Success Manager to own relationships with agency clients. "
            "You will onboard new accounts, drive renewals and act as the voice of the customer."
        ),
        screening_questions=[
            "How do you handle a client who is unhappy and threatening to churn?",
            "Describe how you track the health of your accounts.",
            "Are you comfortable with occasional travel?",
        ],
    ),
]  # fmt: skip


@dataclass
class Job:
    company: str
    title: str
    start_year: int
    end_year: int | None  # None = present
    highlights: list[str]


@dataclass
class Resume:
    file: str
    layout: str
    role: str
    name: str
    email: str
    phone: str
    location: str
    current_title: str
    total_experience_years: int
    skills: list[str]
    languages: list[str]
    summary: str
    experience: list[Job] = field(default_factory=list)
    education: list[dict[str, str | int]] = field(default_factory=list)


def _phone(rng: random.Random) -> str:
    digits = str(rng.choice("6789")) + "".join(str(rng.randint(0, 9)) for _ in range(9))
    style = rng.randrange(4)
    if style == 0:
        return f"+91 {digits[:5]} {digits[5:]}"
    if style == 1:
        return f"+91-{digits}"
    if style == 2:
        return f"0{digits[:5]} {digits[5:]}"
    return digits


def _email(rng: random.Random, first: str, last: str) -> str:
    local = rng.choice(
        [f"{first}.{last}", f"{first}{last[0]}", f"{first[0]}{last}", f"{first}_{last}"]
    )
    number = rng.choice(["", str(rng.randint(1, 99))])
    domain = rng.choice(["example.com", "example.org", "example.net"])
    return f"{local}{number}@{domain}".lower()


def _skills(rng: random.Random, role: Role) -> list[str]:
    """Mix of JD-matching and non-matching skills, so candidates range from strong to weak fits."""
    core = rng.sample(role.core_skills, rng.randint(1, len(role.core_skills)))
    extra = rng.sample(role.extra_skills, rng.randint(0, 3))
    other = rng.sample(role.other_skills, rng.randint(0, 3))
    skills = core + extra + other
    rng.shuffle(skills)
    return skills


def _experience(rng: random.Random, fake: Faker, role: Role, years: int) -> list[Job]:
    jobs: list[Job] = []
    end: int | None = None
    remaining = years
    level = min(len(role.titles) - 1, years // 4)
    while remaining > 0 and len(jobs) < 3:
        span = remaining if len(jobs) == 2 else rng.randint(1, max(1, remaining))
        start = (end or CURRENT_YEAR) - span
        company = f"{fake.last_name()} {rng.choice(COMPANY_SUFFIXES)}"
        duties = [
            d.format(n=rng.randint(2, 50), p=rng.randint(10, 60), k=rng.randint(2, 12))
            for d in rng.sample(role.duties, rng.randint(2, 3))
        ]
        jobs.append(Job(company, role.titles[max(0, level)], start, end, duties))
        end, remaining, level = start, remaining - span, level - 1
    return jobs


def make_resumes(seed: int, count: int) -> list[Resume]:
    rng = random.Random(seed)
    fake = Faker("en_IN")
    fake.seed_instance(seed)
    names: set[str] = set()
    resumes = []
    for index in range(count):
        role = ROLES[index % len(ROLES)]
        while True:
            first, last = rng.choice(FIRST_NAMES), rng.choice(LAST_NAMES)
            if f"{first} {last}" not in names:
                names.add(f"{first} {last}")
                break
        years = rng.randint(1, 12)
        experience = _experience(rng, fake, role, years)
        graduation = (experience[-1].start_year if experience else CURRENT_YEAR) - rng.randint(0, 1)
        city = rng.choice(CITIES)
        skills = _skills(rng, role)
        current_title = experience[0].title
        resumes.append(
            Resume(
                file=f"resume_{index + 1:02d}.pdf",
                layout=LAYOUTS[index % len(LAYOUTS)],
                role=role.slug,
                name=f"{first} {last}",
                email=_email(rng, first, last),
                phone=_phone(rng),
                location=city,
                current_title=current_title,
                total_experience_years=years,
                skills=skills,
                languages=["English", *rng.sample(LANGUAGES[1:], rng.randint(1, 2))],
                summary=(
                    f"{current_title} with {years} year{'s' if years > 1 else ''} of experience "
                    f"in {', '.join(skills[:3])}. Based in {city}."
                ),
                experience=experience,
                education=[
                    {
                        "degree": rng.choice(DEGREES[role.family]),
                        "institution": rng.choice(INSTITUTE_FORMS).format(city=rng.choice(CITIES)),
                        "year": graduation,
                    }
                ],
            )
        )
    return resumes


def job_bodies() -> list[dict]:
    """Request bodies for POST /jobs."""
    return [
        {
            "title": role.title,
            "jd_text": role.jd_text,
            "must_haves": role.core_skills,
            "nice_to_haves": role.extra_skills,
            "screening_questions": role.screening_questions,
        }
        for role in ROLES
    ]


# --- PDF rendering ---------------------------------------------------------------------------

_STYLES = getSampleStyleSheet()
_BODY = ParagraphStyle("body", parent=_STYLES["BodyText"], fontSize=9.5, leading=12.5)
_SMALL = ParagraphStyle("small", parent=_BODY, fontSize=8.5, leading=11)
_H1 = ParagraphStyle("h1", parent=_STYLES["Title"], fontSize=18, alignment=0, spaceAfter=2)
_H2 = ParagraphStyle("h2", parent=_STYLES["Heading3"], fontSize=11, spaceBefore=8, spaceAfter=3)


def _years(job: Job, style: int) -> str:
    end = "Present" if job.end_year is None else str(job.end_year)
    return [f"{job.start_year} - {end}", f"{job.start_year} to {end}", f"{job.start_year}-{end}"][
        style
    ]


def _contact(resume: Resume) -> str:
    return f"{resume.email} | {resume.phone} | {resume.location}"


# What each layout prints, shared by the renderers and the manifest so the two cannot drift:
# the manifest is the ground truth for what a parser can find in each PDF.
LAYOUTS_WITHOUT_SUMMARY = frozenset({"table"})


def printed_highlights(layout: str, job: Job) -> list[str]:
    """Highlights as the layout prints them: the minimal layout writes them as sentences."""
    if layout == "minimal":
        return [f"{highlight}." for highlight in job.highlights]
    return list(job.highlights)


def printed_summary(resume: Resume) -> str | None:
    return None if resume.layout in LAYOUTS_WITHOUT_SUMMARY else resume.summary


def manifest_entry(resume: Resume) -> dict:
    """The resume as printed in its PDF (the name's case aside: minimal prints it upper-case)."""
    entry = {**asdict(resume), "file": f"resumes/{resume.file}"}
    entry["summary"] = printed_summary(resume)
    for job_entry, job in zip(entry["experience"], resume.experience, strict=True):
        job_entry["highlights"] = printed_highlights(resume.layout, job)
    return entry


def _experience_flow(resume: Resume, date_style: int) -> list:
    flow = []
    for job in resume.experience:
        flow.append(
            Paragraph(f"<b>{job.title}</b>, {job.company} ({_years(job, date_style)})", _BODY)
        )
        flow += [Paragraph(f"- {h}", _BODY) for h in printed_highlights(resume.layout, job)]
        flow.append(Spacer(1, 3))
    return flow


def _education_flow(resume: Resume) -> list:
    return [
        Paragraph(f"{e['degree']}, {e['institution']} ({e['year']})", _BODY)
        for e in resume.education
    ]


def _render_classic(resume: Resume, path: Path) -> None:
    flow = [
        Paragraph(resume.name, _H1),
        Paragraph(_contact(resume), _SMALL),
        Paragraph("Summary", _H2),
        Paragraph(resume.summary, _BODY),
        Paragraph("Experience", _H2),
        *_experience_flow(resume, 0),
        Paragraph("Education", _H2),
        *_education_flow(resume),
        Paragraph("Skills", _H2),
        Paragraph(", ".join(resume.skills), _BODY),
        Paragraph("Languages", _H2),
        Paragraph(", ".join(resume.languages), _BODY),
    ]
    SimpleDocTemplate(str(path), pagesize=A4, title=resume.name, invariant=1).build(flow)


def _render_two_column(resume: Resume, path: Path) -> None:
    width, height = A4
    margin, gap, side = 15 * mm, 6 * mm, 55 * mm
    doc = BaseDocTemplate(str(path), pagesize=A4, title=resume.name, invariant=1)
    left = Frame(margin, margin, side, height - 2 * margin, id="side")
    right = Frame(margin + side + gap, margin, width - 2 * margin - side - gap, height - 2 * margin)
    doc.addPageTemplates([PageTemplate(frames=[left, right])])
    flow = [
        Paragraph(resume.name, _H1),
        Paragraph("Contact", _H2),
        Paragraph(resume.email, _SMALL),
        Paragraph(resume.phone, _SMALL),
        Paragraph(resume.location, _SMALL),
        Paragraph("Skills", _H2),
        *[Paragraph(skill, _SMALL) for skill in resume.skills],
        Paragraph("Languages", _H2),
        Paragraph(", ".join(resume.languages), _SMALL),
        FrameBreak(),
        Paragraph("Profile", _H2),
        Paragraph(resume.summary, _BODY),
        Paragraph("Work Experience", _H2),
        *_experience_flow(resume, 1),
        Paragraph("Education", _H2),
        *_education_flow(resume),
    ]
    doc.build(flow)


def _render_table(resume: Resume, path: Path) -> None:
    grid = TableStyle(
        [
            ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ]
    )
    details = Table(
        [["Name", resume.name], ["Email", resume.email], ["Phone", resume.phone],
         ["Location", resume.location], ["Experience", f"{resume.total_experience_years} years"]],
        colWidths=[35 * mm, 130 * mm],
    )  # fmt: skip
    details.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.4, colors.grey)]))
    jobs = Table(
        [["Company", "Role", "Period", "Highlights"]]
        + [
            [
                Paragraph(job.company, _SMALL),
                Paragraph(job.title, _SMALL),
                _years(job, 2),
                Paragraph("<br/>".join(printed_highlights(resume.layout, job)), _SMALL),
            ]
            for job in resume.experience
        ],
        colWidths=[38 * mm, 32 * mm, 22 * mm, 78 * mm],
    )
    jobs.setStyle(grid)
    flow = [
        Paragraph("Curriculum Vitae", _H1),
        details,
        Paragraph("Professional Experience", _H2),
        jobs,
        Paragraph("Key Skills", _H2),
        Paragraph(" | ".join(resume.skills), _BODY),
        Paragraph("Education", _H2),
        *_education_flow(resume),
        Paragraph("Languages Known", _H2),
        Paragraph(", ".join(resume.languages), _BODY),
    ]
    SimpleDocTemplate(str(path), pagesize=A4, title=resume.name, invariant=1).build(flow)


def _render_minimal(resume: Resume, path: Path) -> None:
    lines = [
        Paragraph(f"<b>{resume.name.upper()}</b>", _BODY),
        Paragraph(f"{resume.location} / {resume.phone} / {resume.email}", _SMALL),
        Spacer(1, 6),
        Paragraph(resume.summary, _SMALL),
        Spacer(1, 6),
        Paragraph(f"<b>Skills:</b> {'; '.join(resume.skills)}", _SMALL),
        Spacer(1, 6),
    ]
    for job in resume.experience:
        lines.append(Paragraph(f"{_years(job, 2)}: {job.title} at {job.company}", _SMALL))
        lines.append(Paragraph(" ".join(printed_highlights(resume.layout, job)), _SMALL))
    lines.append(Spacer(1, 6))
    lines += [
        Paragraph(f"Education: {e['degree']}, {e['institution']}, {e['year']}", _SMALL)
        for e in resume.education
    ]
    lines.append(Paragraph(f"Languages: {', '.join(resume.languages)}", _SMALL))
    SimpleDocTemplate(str(path), pagesize=A4, title=resume.name, invariant=1).build(lines)


_RENDERERS = {
    "classic": _render_classic,
    "two_column": _render_two_column,
    "table": _render_table,
    "minimal": _render_minimal,
}


def _write_bad_files(bad_dir: Path, sample_pdf: Path) -> list[dict[str, str]]:
    """Files that must fail: rejected by the upload endpoint or dead-lettered by the worker."""
    bad_dir.mkdir(parents=True, exist_ok=True)

    image_only = bad_dir / "image_only.pdf"  # vector shapes, no text layer (like a scan)
    c = canvas.Canvas(str(image_only), pagesize=A4, invariant=1)
    for row in range(40):
        c.rect(20 * mm, (270 - row * 6) * mm, (40 + (row * 37) % 120) * mm, 3 * mm, fill=1)
    c.save()

    (bad_dir / "corrupted.pdf").write_bytes(sample_pdf.read_bytes()[:400])  # valid header only
    (bad_dir / "empty.pdf").write_bytes(b"")
    (bad_dir / "not_a_pdf.pdf").write_bytes(b"Name: Test Candidate\nThis is plain text.\n")

    return [
        {"file": "bad/image_only.pdf", "expected": "dead-lettered: no extractable text"},
        {"file": "bad/corrupted.pdf", "expected": "dead-lettered: invalid PDF"},
        {"file": "bad/empty.pdf", "expected": "rejected by API: 400 empty file"},
        {"file": "bad/not_a_pdf.pdf", "expected": "rejected by API: 415 not a PDF"},
    ]


def generate(out: Path, seed: int = 42, count: int = 30) -> dict:
    """Write JDs, resumes, bad files and manifest.json under `out`. Returns the manifest."""
    rl_config.invariant = 1  # no timestamps/random IDs in PDFs: same seed, same bytes
    for sub in ("jds", "resumes", "bad"):
        shutil.rmtree(out / sub, ignore_errors=True)
        (out / sub).mkdir(parents=True)

    jd_files = []
    for index, (role, body) in enumerate(zip(ROLES, job_bodies(), strict=True), start=1):
        name = f"jd_{index:02d}_{role.slug}.json"
        (out / "jds" / name).write_text(json.dumps(body, indent=2) + "\n")
        jd_files.append(f"jds/{name}")

    resumes = make_resumes(seed, count)
    for resume in resumes:
        _RENDERERS[resume.layout](resume, out / "resumes" / resume.file)

    manifest = {
        "seed": seed,
        "note": (
            "Synthetic data. Every person, company, email and phone number is fictional. "
            "Resume fields record what each PDF prints: summary is null where the layout has "
            "none (table), highlights carry the layout's punctuation (minimal: full stops), "
            "and names are in proper case although the minimal layout prints them upper-case."
        ),
        "jds": jd_files,
        "resumes": [manifest_entry(r) for r in resumes],
        "bad_files": _write_bad_files(out / "bad", out / "resumes" / resumes[0].file),
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--out", type=Path, default=Path("data"), help="output folder (git-ignored)"
    )
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--count", type=int, default=30, help="number of resumes")
    args = parser.parse_args()

    manifest = generate(args.out, args.seed, args.count)
    print(
        f"Wrote {len(manifest['jds'])} JDs, {len(manifest['resumes'])} resumes and "
        f"{len(manifest['bad_files'])} bad files to {args.out}/"
    )


if __name__ == "__main__":
    main()
