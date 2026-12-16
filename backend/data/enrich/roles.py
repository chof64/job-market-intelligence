"""Deterministic role-family classifier for normalized job postings."""

import re
from collections.abc import Iterable

from data.normalize import strip_gender_tags
from schemas.analysis import RoleFamily


def _kw(*phrases: str) -> tuple[re.Pattern[str], ...]:
    return tuple(
        re.compile(rf"(?<![A-Za-z0-9_]){re.escape(phrase)}(?![A-Za-z0-9_])", re.IGNORECASE)
        for phrase in phrases
    )


# Ordered priority rules evaluated against the cleaned job title.
# More specific roles come before broader engineering/business roles.
_TITLE_RULES: tuple[tuple[RoleFamily, tuple[re.Pattern[str], ...]], ...] = (
    (
        "engineering_management",
        _kw(
            "engineering manager",
            "vp of engineering",
            "vp engineering",
            "head of engineering",
            "director of engineering",
            "chief technology officer",
            "cto",
            "software development manager",
            "technical manager",
            "development manager",
        ),
    ),
    (
        "ai_engineering",
        _kw(
            "ai engineer",
            "ai software engineer",
            "llm engineer",
            "genai engineer",
            "generative ai engineer",
            "generative ai",
            "prompt engineer",
            "agentic ai",
            "applied ai engineer",
            "ai developer",
            "ai architect",
        ),
    ),
    (
        "data_science_ml",
        _kw(
            "machine learning engineer",
            "machine learning scientist",
            "ml engineer",
            "mlops engineer",
            "mlops",
            "data scientist",
            "applied scientist",
            "research scientist",
            "nlp engineer",
            "computer vision engineer",
            "deep learning engineer",
            "ai researcher",
            "ai scientist",
        ),
    ),
    (
        "data_engineering",
        _kw(
            "data engineer",
            "analytics engineer",
            "data platform engineer",
            "etl developer",
            "etl engineer",
            "big data engineer",
            "data warehouse engineer",
            "data pipeline engineer",
        ),
    ),
    (
        "data_analytics",
        _kw(
            "data analyst",
            "bi analyst",
            "bi developer",
            "business intelligence analyst",
            "business intelligence developer",
            "business intelligence engineer",
            "product analyst",
            "marketing analyst",
            "reporting analyst",
            "insights analyst",
        ),
    ),
    (
        "security_engineering",
        _kw(
            "security engineer",
            "application security",
            "appsec",
            "devsecops",
            "information security",
            "infosec",
            "cybersecurity",
            "cyber security",
            "penetration tester",
            "pentester",
            "soc analyst",
            "security analyst",
            "security architect",
            "cloud security",
        ),
    ),
    (
        "devops_platform",
        _kw(
            "devops",
            "site reliability",
            "sre",
            "platform engineer",
            "cloud engineer",
            "cloud architect",
            "infrastructure engineer",
            "systems engineer",
            "release engineer",
            "build engineer",
            "kubernetes engineer",
        ),
    ),
    (
        "qa_testing",
        _kw(
            "qa engineer",
            "quality assurance",
            "sdet",
            "test automation",
            "automation tester",
            "test engineer",
            "software tester",
            "qa analyst",
            "qa lead",
        ),
    ),
    (
        "embedded_systems",
        _kw(
            "embedded software",
            "embedded engineer",
            "embedded systems",
            "firmware engineer",
            "firmware developer",
            "fpga engineer",
            "robotics engineer",
            "hardware engineer",
            "iot engineer",
        ),
    ),
    (
        "mobile_engineering",
        _kw(
            "mobile engineer",
            "mobile developer",
            "ios engineer",
            "ios developer",
            "android engineer",
            "android developer",
            "react native developer",
            "react native engineer",
            "flutter developer",
            "flutter engineer",
        ),
    ),
    (
        "fullstack_engineering",
        _kw(
            "full stack",
            "full-stack",
            "fullstack",
        ),
    ),
    (
        "frontend_engineering",
        _kw(
            "frontend",
            "front-end",
            "front end",
            "ui engineer",
            "ui developer",
            "web developer",
            "react developer",
            "react engineer",
            "angular developer",
            "vue developer",
            "javascript developer",
            "typescript developer",
        ),
    ),
    (
        "backend_engineering",
        _kw(
            "backend",
            "back-end",
            "back end",
            "api engineer",
            "api developer",
            "distributed systems",
            "python developer",
            "python engineer",
            "java developer",
            "java engineer",
            "golang developer",
            "golang engineer",
            "go developer",
            "go engineer",
            "rust developer",
            "rust engineer",
            "node.js developer",
            "nodejs developer",
            "php developer",
            "ruby developer",
            "rails developer",
            ".net developer",
            "c# developer",
            "c++ developer",
            "scala developer",
            "kotlin developer",
        ),
    ),
    (
        "product_management",
        _kw(
            "product manager",
            "product owner",
            "head of product",
            "vp of product",
            "vp product",
            "director of product",
            "technical product manager",
            "group product manager",
            "product lead",
        ),
    ),
    (
        "design_ux",
        _kw(
            "product designer",
            "ux designer",
            "ui designer",
            "ui/ux",
            "ux/ui",
            "ux researcher",
            "user researcher",
            "interaction designer",
            "design systems",
            "visual designer",
            "graphic designer",
            "brand designer",
            "head of design",
            "design lead",
        ),
    ),
    (
        "sales_gtm",
        _kw(
            "account executive",
            "sales representative",
            "sales manager",
            "sales director",
            "sales engineer",
            "solutions engineer",
            "solution architect",
            "solutions architect",
            "pre-sales",
            "presales",
            "business development",
            "sdr",
            "bdr",
            "revenue operations",
            "revops",
            "gtm",
            "partnerships manager",
            "enterprise sales",
            "head of sales",
        ),
    ),
    (
        "marketing",
        _kw(
            "marketing manager",
            "growth manager",
            "growth marketer",
            "digital marketing",
            "content marketing",
            "product marketing",
            "performance marketing",
            "demand generation",
            "seo specialist",
            "seo manager",
            "brand manager",
            "social media manager",
            "copywriter",
            "head of marketing",
            "cmo",
        ),
    ),
    (
        "customer_success",
        _kw(
            "customer success",
            "customer support",
            "technical support",
            "support engineer",
            "client success",
            "account manager",
            "customer experience",
            "service desk",
            "help desk",
            "it support",
        ),
    ),
    (
        "finance_ops",
        _kw(
            "finance manager",
            "financial analyst",
            "financial controller",
            "accountant",
            "accounting",
            "fp&a",
            "chief financial officer",
            "cfo",
            "operations manager",
            "business operations",
            "legal counsel",
            "general counsel",
            "compliance manager",
            "procurement",
            "payroll",
            "bookkeeper",
        ),
    ),
    (
        "hr_recruiting",
        _kw(
            "recruiter",
            "talent acquisition",
            "people operations",
            "people partner",
            "hr manager",
            "hr business partner",
            "hrbp",
            "human resources",
            "head of people",
            "chief people officer",
        ),
    ),
)

_GENERIC_SWE_PATTERNS = _kw(
    "software engineer",
    "software developer",
    "software architect",
    "application developer",
    "systems developer",
    "founding engineer",
    "product engineer",
    "principal engineer",
    "staff engineer",
    "lead engineer",
    "lead developer",
    "senior engineer",
    "senior developer",
    "programmer",
)

_FRONTEND_SKILLS = frozenset(
    {"React", "Next.js", "Vue.js", "Angular", "Svelte", "Tailwind CSS", "HTML/CSS"}
)
_BACKEND_SKILLS = frozenset(
    {
        "FastAPI",
        "Django",
        "Flask",
        "Spring Boot",
        "Express.js",
        "NestJS",
        "Ruby on Rails",
        "Laravel",
        ".NET",
        "gRPC",
        "PostgreSQL",
        "MySQL",
        "MongoDB",
        "Redis",
        "Go",
        "Rust",
        "Java",
        "Python",
        "C#",
        "PHP",
        "Ruby",
    }
)
_MOBILE_SKILLS = frozenset({"iOS", "Android", "Swift", "React Native", "Flutter", "Dart"})
_DATA_AI_SKILLS = frozenset(
    {
        "PyTorch",
        "TensorFlow",
        "scikit-learn",
        "LLMs",
        "LangChain",
        "LangGraph",
        "RAG",
        "Spark",
        "Airflow",
        "dbt",
    }
)
_DEVOPS_SKILLS = frozenset(
    {"Kubernetes", "Terraform", "Ansible", "Helm", "ArgoCD", "Prometheus", "Grafana"}
)
_FULLSTACK_TAG_PATTERNS = _kw("full stack", "full-stack", "fullstack")


def _disambiguate_generic_swe(skills: set[str], tags_text: str) -> RoleFamily:
    """Refine a generic Software Engineer title using extracted skills/tags when clear."""
    if any(pattern.search(tags_text) for pattern in _FULLSTACK_TAG_PATTERNS):
        return "fullstack_engineering"

    has_fe = bool(skills & _FRONTEND_SKILLS)
    has_be = bool(skills & _BACKEND_SKILLS)
    has_mobile = bool(skills & _MOBILE_SKILLS)
    has_data_ai = len(skills & _DATA_AI_SKILLS) >= 2
    has_devops = len(skills & _DEVOPS_SKILLS) >= 2

    if has_mobile and not has_fe and not has_be:
        return "mobile_engineering"
    if has_fe and has_be:
        return "fullstack_engineering"
    if has_fe and not has_be:
        return "frontend_engineering"
    if has_data_ai and not has_fe:
        return "data_science_ml"
    if has_devops and not has_fe and not has_be:
        return "devops_platform"
    return "software_engineering"


def classify_role_family(
    title: str,
    *,
    tags: Iterable[str] = (),
    skills: Iterable[str] = (),
) -> RoleFamily:
    """Classify a posting into a canonical RoleFamily from its title, tags, and skills."""
    cleaned_title = strip_gender_tags(title or "").strip()
    if cleaned_title:
        for family, patterns in _TITLE_RULES:
            if any(pattern.search(cleaned_title) for pattern in patterns):
                return family

        if any(pattern.search(cleaned_title) for pattern in _GENERIC_SWE_PATTERNS):
            tags_text = " ".join(tags)
            return _disambiguate_generic_swe(set(skills), tags_text)

    # Secondary fallback: check board tags when title is unconventional (e.g. "Wizard").
    tags_text = " ".join(tag.strip() for tag in tags if tag and tag.strip())
    if tags_text:
        for family, patterns in _TITLE_RULES:
            if any(pattern.search(tags_text) for pattern in patterns):
                return family
        if any(pattern.search(tags_text) for pattern in _GENERIC_SWE_PATTERNS):
            return _disambiguate_generic_swe(set(skills), tags_text)

    return "other"
