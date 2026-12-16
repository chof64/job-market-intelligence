"""Curated skill taxonomy and deterministic alias-merging extractor."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

SkillCategory = Literal[
    "language",
    "frontend_mobile",
    "backend_api",
    "database",
    "cloud_infra",
    "devops",
    "data_ai",
    "qa_security",
    "product_business",
]


@dataclass(frozen=True)
class SkillSpec:
    """One canonical skill with its category, alias terms, and optional custom regexes."""

    canonical: str
    category: SkillCategory
    aliases: tuple[str, ...] = ()
    case_sensitive: bool = False
    # Custom compiled patterns override default alias regex generation when set.
    custom_patterns: tuple[re.Pattern[str], ...] = ()
    # Exact lowercase tag/skill tokens that unambiguously map to this skill.
    exact_tags: tuple[str, ...] = ()


def _compile_alias(alias: str, *, case_sensitive: bool = False) -> re.Pattern[str]:
    """Compile a boundary-safe regex for a skill alias (supports C++, C#, .NET, Node.js)."""
    flags = 0 if case_sensitive else re.IGNORECASE
    escaped = re.escape(alias)
    # Prevent matching inside alphanumeric words or colliding C with C++/C#.
    prefix = r"(?<![A-Za-z0-9_])"
    suffix = r"(?![A-Za-z0-9_+#])" if alias[-1].isalnum() else r"(?![A-Za-z0-9_])"
    return re.compile(f"{prefix}{escaped}{suffix}", flags)


# Custom patterns for short or English-ambiguous technology names.
_GO_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_])golang(?![A-Za-z0-9_])", re.IGNORECASE),
    re.compile(
        r"(?<![A-Za-z0-9_])Go\s+(?i:developer|engineer|programming|language|services|microservices|backend|codebase)\b"
    ),
    re.compile(
        r"(?i:Python|Rust|Java|TypeScript|JavaScript|C\+\+|Kotlin|Ruby|PHP|Scala)\s*(?:/|,|&|(?i:\bor\b|\band\b))\s*Go(?![A-Za-z0-9_])"
    ),
    re.compile(
        r"(?<![A-Za-z0-9_])Go\s*(?:/|,|&)\s*(?i:Python|Rust|Java|TypeScript|JavaScript|C\+\+|Kotlin|Ruby|PHP|Scala)\b"
    ),
    re.compile(
        r"(?i:\b(?:written in|built in|experience (?:with|in)|proficiency in|proficient in))\s+Go(?![A-Za-z0-9_])"
    ),
)

_R_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_])RStudio(?![A-Za-z0-9_])", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9_])R\s+(?i:programming)\b"),
    re.compile(
        r"(?i:Python|SQL|SAS|Stata|MATLAB)\s*(?:/|,|&|(?i:\bor\b|\band\b))\s*R(?![A-Za-z0-9_+#])"
    ),
    re.compile(r"(?<![A-Za-z0-9_])R\s*(?:/|,|&)\s*(?i:Python|SQL|SAS|Stata)\b"),
    re.compile(
        r"(?i:\b(?:experience (?:with|in)|proficiency in|proficient in|statistical modeling in))\s+R(?![A-Za-z0-9_+#])"
    ),
)

_C_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_])C\s*/\s*C\+\+(?![A-Za-z0-9_])"),
    re.compile(r"(?<![A-Za-z0-9_])(?:embedded|ANSI)\s+C(?![A-Za-z0-9_+#])", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9_])C\s+programming(?![A-Za-z0-9_])", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9_])C\s*,\s*C\+\+(?![A-Za-z0-9_])"),
)

_SWIFT_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_])SwiftUI(?![A-Za-z0-9_])", re.IGNORECASE),
    re.compile(
        r"(?<![A-Za-z0-9_])Swift(?![A-Za-z0-9_]).{0,200}(?:iOS|Xcode|UIKit|Objective-C|Cocoa|mobile|Kotlin|Flutter|Apple)",
        re.DOTALL,
    ),
    re.compile(
        r"(?:iOS|Xcode|UIKit|Objective-C|Cocoa|Kotlin|Flutter).{0,200}(?<![A-Za-z0-9_])Swift(?![A-Za-z0-9_])",
        re.DOTALL,
    ),
)

_SPARK_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_])(?:Apache\s+Spark|PySpark)(?![A-Za-z0-9_])", re.IGNORECASE),
    re.compile(
        r"(?:Hadoop|Databricks|Kafka|Airflow|Scala|Snowflake|BigQuery|ETL|Big Data|Data Pipeline).{0,250}(?<![A-Za-z0-9_])Spark(?![A-Za-z0-9_])",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?<![A-Za-z0-9_])Spark(?![A-Za-z0-9_]).{0,250}(?:Hadoop|Databricks|Kafka|Airflow|Scala|Snowflake|BigQuery|ETL|Big Data|Data Pipeline)",
        re.IGNORECASE | re.DOTALL,
    ),
)

_REACT_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_])React(?:\.js|JS)(?![A-Za-z0-9_])", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9_])React(?![A-Za-z0-9_]|\s+Native\b)", re.IGNORECASE),
)

_EXCEL_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_])(?:Microsoft|MS)\s+Excel(?![A-Za-z0-9_])", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9_])Excel(?![A-Za-z0-9_])"),
)

_RUST_PATTERNS = (
    re.compile(r"(?<!anti-)(?<![A-Za-z0-9_])Rust(?!-free)(?![A-Za-z0-9_])", re.IGNORECASE),
)


SKILL_TAXONOMY: tuple[SkillSpec, ...] = (
    # Languages
    SkillSpec("Python", "language", ("Python", "Python3", "Python 3")),
    SkillSpec("TypeScript", "language", ("TypeScript",)),
    SkillSpec("JavaScript", "language", ("JavaScript", "JS", "ECMAScript", "ES6")),
    SkillSpec("Go", "language", custom_patterns=_GO_PATTERNS, exact_tags=("go", "golang")),
    SkillSpec("Rust", "language", custom_patterns=_RUST_PATTERNS, exact_tags=("rust",)),
    SkillSpec("Java", "language", ("Java",)),
    SkillSpec("Kotlin", "language", ("Kotlin",)),
    SkillSpec("C++", "language", ("C++",), exact_tags=("c++", "cpp")),
    SkillSpec("C#", "language", ("C#",), exact_tags=("c#", "csharp")),
    SkillSpec("C", "language", custom_patterns=_C_PATTERNS, exact_tags=("c", "c-lang")),
    SkillSpec("Ruby", "language", ("Ruby",)),
    SkillSpec("PHP", "language", ("PHP",)),
    SkillSpec("Swift", "language", custom_patterns=_SWIFT_PATTERNS, exact_tags=("swift",)),
    SkillSpec("Scala", "language", ("Scala",)),
    SkillSpec("SQL", "language", ("SQL",)),
    SkillSpec("R", "language", custom_patterns=_R_PATTERNS, exact_tags=("r", "r-lang", "rstudio")),
    SkillSpec("Bash", "language", ("Bash", "Shell Scripting", "Shell Script")),
    SkillSpec("Elixir", "language", ("Elixir",)),
    SkillSpec("Dart", "language", ("Dart",)),
    # Frontend & Mobile
    SkillSpec(
        "React",
        "frontend_mobile",
        custom_patterns=_REACT_PATTERNS,
        exact_tags=("react", "reactjs", "react.js"),
    ),
    SkillSpec("Next.js", "frontend_mobile", ("Next.js", "NextJS")),
    SkillSpec(
        "Vue.js",
        "frontend_mobile",
        ("Vue.js", "VueJS", "Vue 3", "Vue 2"),
        exact_tags=("vue", "vue.js", "vuejs"),
    ),
    SkillSpec("Angular", "frontend_mobile", ("Angular", "AngularJS")),
    SkillSpec("Svelte", "frontend_mobile", ("Svelte", "SvelteKit")),
    SkillSpec("Tailwind CSS", "frontend_mobile", ("Tailwind CSS", "TailwindCSS", "Tailwind")),
    SkillSpec("HTML/CSS", "frontend_mobile", ("HTML", "HTML5", "CSS", "CSS3", "SCSS", "Sass")),
    SkillSpec("React Native", "frontend_mobile", ("React Native",)),
    SkillSpec("Flutter", "frontend_mobile", ("Flutter",)),
    SkillSpec("iOS", "frontend_mobile", ("iOS",), case_sensitive=True, exact_tags=("ios",)),
    SkillSpec("Android", "frontend_mobile", ("Android",)),
    SkillSpec("GraphQL", "frontend_mobile", ("GraphQL",)),
    SkillSpec("Webpack", "frontend_mobile", ("Webpack",)),
    SkillSpec("Vite", "frontend_mobile", ("Vite",), case_sensitive=True, exact_tags=("vite",)),
    # Backend & APIs
    SkillSpec(
        "Node.js",
        "backend_api",
        ("Node.js", "NodeJS", "Node js"),
        exact_tags=("node", "nodejs", "node.js"),
    ),
    SkillSpec("FastAPI", "backend_api", ("FastAPI",)),
    SkillSpec("Django", "backend_api", ("Django",)),
    SkillSpec("Flask", "backend_api", ("Flask",)),
    SkillSpec("Spring Boot", "backend_api", ("Spring Boot", "Spring Framework")),
    SkillSpec(
        "Express.js",
        "backend_api",
        ("Express.js", "ExpressJS"),
        exact_tags=("express", "expressjs", "express.js"),
    ),
    SkillSpec("NestJS", "backend_api", ("NestJS", "Nest.js")),
    SkillSpec("Ruby on Rails", "backend_api", ("Ruby on Rails", "Rails")),
    SkillSpec("Laravel", "backend_api", ("Laravel",)),
    SkillSpec(
        ".NET",
        "backend_api",
        (".NET", "ASP.NET", "dotnet"),
        exact_tags=(".net", "dotnet", "asp.net"),
    ),
    SkillSpec("gRPC", "backend_api", ("gRPC",)),
    SkillSpec(
        "REST APIs",
        "backend_api",
        ("REST API", "REST APIs", "RESTful", "RESTful API", "RESTful APIs"),
    ),
    SkillSpec("Microservices", "backend_api", ("Microservices", "Microservice")),
    SkillSpec("WebSockets", "backend_api", ("WebSockets", "WebSocket")),
    # Databases & Storage
    SkillSpec("PostgreSQL", "database", ("PostgreSQL", "Postgres", "psql")),
    SkillSpec("MySQL", "database", ("MySQL", "MariaDB")),
    SkillSpec("MongoDB", "database", ("MongoDB", "Mongo")),
    SkillSpec("Redis", "database", ("Redis",)),
    SkillSpec("Elasticsearch", "database", ("Elasticsearch", "Elastic Search", "OpenSearch")),
    SkillSpec("SQLite", "database", ("SQLite",)),
    SkillSpec("DynamoDB", "database", ("DynamoDB",)),
    SkillSpec("Cassandra", "database", ("Cassandra",)),
    SkillSpec("ClickHouse", "database", ("ClickHouse",)),
    SkillSpec("Snowflake", "database", ("Snowflake",)),
    SkillSpec("BigQuery", "database", ("BigQuery", "Big Query")),
    SkillSpec("Databricks", "database", ("Databricks",)),
    SkillSpec("Redshift", "database", ("Redshift", "Amazon Redshift")),
    SkillSpec("DuckDB", "database", ("DuckDB",)),
    SkillSpec("Supabase", "database", ("Supabase",)),
    SkillSpec("SQL Server", "database", ("SQL Server", "MSSQL", "T-SQL")),
    SkillSpec("Oracle DB", "database", ("Oracle Database", "Oracle DB", "PL/SQL")),
    SkillSpec("Prisma", "database", ("Prisma",)),
    SkillSpec("SQLAlchemy", "database", ("SQLAlchemy",)),
    # Cloud & Infrastructure
    SkillSpec("AWS", "cloud_infra", ("AWS", "Amazon Web Services")),
    SkillSpec("GCP", "cloud_infra", ("GCP", "Google Cloud", "Google Cloud Platform")),
    SkillSpec("Azure", "cloud_infra", ("Azure", "Microsoft Azure")),
    SkillSpec("Docker", "cloud_infra", ("Docker",)),
    SkillSpec("Kubernetes", "cloud_infra", ("Kubernetes", "K8s")),
    SkillSpec("Terraform", "cloud_infra", ("Terraform", "OpenTofu")),
    SkillSpec("Ansible", "cloud_infra", ("Ansible",)),
    SkillSpec("Helm", "cloud_infra", ("Helm",)),
    SkillSpec("Linux", "cloud_infra", ("Linux", "Ubuntu", "Unix")),
    SkillSpec("Nginx", "cloud_infra", ("Nginx",)),
    SkillSpec("Cloudflare", "cloud_infra", ("Cloudflare",)),
    SkillSpec("Vercel", "cloud_infra", ("Vercel",)),
    SkillSpec("Serverless", "cloud_infra", ("Serverless", "AWS Lambda")),
    # DevOps & Observability
    SkillSpec("CI/CD", "devops", ("CI/CD", "CICD")),
    SkillSpec("GitHub Actions", "devops", ("GitHub Actions",)),
    SkillSpec("GitLab CI", "devops", ("GitLab CI", "GitLab CI/CD")),
    SkillSpec("Jenkins", "devops", ("Jenkins",)),
    SkillSpec("ArgoCD", "devops", ("ArgoCD", "Argo CD")),
    SkillSpec("Prometheus", "devops", ("Prometheus",)),
    SkillSpec("Grafana", "devops", ("Grafana",)),
    SkillSpec("Datadog", "devops", ("Datadog",)),
    SkillSpec("OpenTelemetry", "devops", ("OpenTelemetry", "OTel")),
    SkillSpec("Sentry", "devops", ("Sentry",)),
    SkillSpec("Git", "devops", ("Git",)),
    # Data & AI/ML
    SkillSpec(
        "Spark",
        "data_ai",
        custom_patterns=_SPARK_PATTERNS,
        exact_tags=("spark", "pyspark", "apache spark"),
    ),
    SkillSpec("Airflow", "data_ai", ("Airflow", "Apache Airflow")),
    SkillSpec("dbt", "data_ai", ("dbt",)),
    SkillSpec("Kafka", "data_ai", ("Kafka", "Apache Kafka")),
    SkillSpec("Flink", "data_ai", ("Apache Flink", "Flink")),
    SkillSpec("Pandas", "data_ai", ("Pandas",)),
    SkillSpec("NumPy", "data_ai", ("NumPy",)),
    SkillSpec("PyTorch", "data_ai", ("PyTorch",)),
    SkillSpec("TensorFlow", "data_ai", ("TensorFlow",)),
    SkillSpec("scikit-learn", "data_ai", ("scikit-learn", "sklearn")),
    SkillSpec("LangChain", "data_ai", ("LangChain",)),
    SkillSpec("LangGraph", "data_ai", ("LangGraph",)),
    SkillSpec(
        "LLMs",
        "data_ai",
        ("LLM", "LLMs", "Large Language Model", "Large Language Models", "Generative AI", "GenAI"),
    ),
    SkillSpec("RAG", "data_ai", ("RAG",), case_sensitive=True, exact_tags=("rag",)),
    SkillSpec("NLP", "data_ai", ("NLP",), case_sensitive=True, exact_tags=("nlp",)),
    SkillSpec("Computer Vision", "data_ai", ("Computer Vision",)),
    SkillSpec("MLOps", "data_ai", ("MLOps",)),
    SkillSpec("Hugging Face", "data_ai", ("Hugging Face", "HuggingFace")),
    SkillSpec("OpenAI API", "data_ai", ("OpenAI", "OpenAI API")),
    SkillSpec("Power BI", "data_ai", ("Power BI", "PowerBI")),
    SkillSpec("Tableau", "data_ai", ("Tableau",)),
    SkillSpec("Looker", "data_ai", ("Looker",)),
    SkillSpec("ETL", "data_ai", ("ETL", "ELT")),
    # QA & Security
    SkillSpec("Playwright", "qa_security", ("Playwright",)),
    SkillSpec("Cypress", "qa_security", ("Cypress",)),
    SkillSpec("Selenium", "qa_security", ("Selenium",)),
    SkillSpec("pytest", "qa_security", ("pytest",)),
    SkillSpec("Jest", "qa_security", ("Jest",)),
    SkillSpec("Vitest", "qa_security", ("Vitest",)),
    SkillSpec("OWASP", "qa_security", ("OWASP",)),
    SkillSpec("SOC 2", "qa_security", ("SOC 2", "SOC2")),
    SkillSpec("ISO 27001", "qa_security", ("ISO 27001", "ISO27001")),
    SkillSpec(
        "Penetration Testing", "qa_security", ("Penetration Testing", "Pentesting", "Pen Testing")
    ),
    SkillSpec("AppSec", "qa_security", ("AppSec", "Application Security")),
    SkillSpec("DevSecOps", "qa_security", ("DevSecOps",)),
    SkillSpec("OAuth/OIDC", "qa_security", ("OAuth", "OAuth2", "OAuth 2.0", "OIDC")),
    SkillSpec("IAM", "qa_security", ("IAM",), case_sensitive=True, exact_tags=("iam",)),
    # Product, Design & Business
    SkillSpec("Figma", "product_business", ("Figma",)),
    SkillSpec("Design Systems", "product_business", ("Design Systems", "Design System")),
    SkillSpec("User Research", "product_business", ("User Research", "UX Research")),
    SkillSpec("A/B Testing", "product_business", ("A/B Testing", "AB Testing")),
    SkillSpec("Agile", "product_business", ("Agile",)),
    SkillSpec("Scrum", "product_business", ("Scrum",)),
    SkillSpec("Jira", "product_business", ("Jira",)),
    SkillSpec("Salesforce", "product_business", ("Salesforce",)),
    SkillSpec("HubSpot", "product_business", ("HubSpot",)),
    SkillSpec("SEO", "product_business", ("SEO",), case_sensitive=True, exact_tags=("seo",)),
    SkillSpec("Google Analytics", "product_business", ("Google Analytics", "GA4")),
    SkillSpec(
        "Excel",
        "product_business",
        custom_patterns=_EXCEL_PATTERNS,
        exact_tags=("excel", "ms excel", "microsoft excel"),
    ),
    SkillSpec(
        "Financial Modeling", "product_business", ("Financial Modeling", "Financial Modelling")
    ),
    SkillSpec("SAP", "product_business", ("SAP",), case_sensitive=True, exact_tags=("sap",)),
    SkillSpec("Stripe", "product_business", ("Stripe",)),
)


@dataclass(frozen=True)
class _CompiledSkill:
    canonical: str
    category: SkillCategory
    patterns: tuple[re.Pattern[str], ...]
    exact_tags: frozenset[str]


@dataclass(frozen=True)
class _CombinedAliasMatcher:
    """Single-pass alternation regex mapping matched alias text to canonical skills."""

    pattern: re.Pattern[str]
    case_sensitive: bool
    canonicals_by_match: dict[str, tuple[str, ...]]


def _build_compiled_skills() -> tuple[_CompiledSkill, ...]:
    compiled: list[_CompiledSkill] = []
    for spec in SKILL_TAXONOMY:
        if spec.custom_patterns:
            patterns = spec.custom_patterns
        else:
            patterns = tuple(
                _compile_alias(alias, case_sensitive=spec.case_sensitive) for alias in spec.aliases
            )
        exact = frozenset(
            {
                spec.canonical.casefold(),
                *(a.casefold() for a in spec.aliases),
                *(t.casefold() for t in spec.exact_tags),
            }
        )
        compiled.append(
            _CompiledSkill(
                canonical=spec.canonical,
                category=spec.category,
                patterns=patterns,
                exact_tags=exact,
            )
        )
    return tuple(compiled)


def _build_combined_matchers(
    compiled: tuple[_CompiledSkill, ...],
) -> tuple[tuple[_CombinedAliasMatcher, ...], tuple[_CompiledSkill, ...]]:
    """Combine standard alias skills into 3 fast single-pass regexes + custom skills.

    Standard aliases are grouped by (case_sensitive, alnum_ending) and ordered
    longest-first. Each alias precomputes every standard skill it implies (e.g.
    "Ruby on Rails" -> ("Ruby on Rails", "Ruby"), "SQL Server" -> ("SQL Server",
    "SQL")) so single-pass scanning preserves exact multi-skill matches at a
    fraction of the CPU cost.
    """
    standard_specs = [spec for spec in SKILL_TAXONOMY if not spec.custom_patterns]
    standard_by_name = {item.canonical: item for item in compiled}
    standard_items = [standard_by_name[spec.canonical] for spec in standard_specs]
    custom_items = tuple(
        standard_by_name[spec.canonical] for spec in SKILL_TAXONOMY if spec.custom_patterns
    )

    # Group aliases by (case_sensitive, ends_with_alnum) to preserve _compile_alias boundaries.
    buckets: dict[tuple[bool, bool], list[str]] = {}
    for spec in standard_specs:
        for alias in spec.aliases:
            key = (spec.case_sensitive, alias[-1].isalnum())
            buckets.setdefault(key, []).append(alias)

    matchers: list[_CombinedAliasMatcher] = []
    for (case_sensitive, ends_alnum), raw_aliases in buckets.items():
        # Deduplicate while ordering longest-first so multi-word aliases win.
        seen_keys: set[str] = set()
        unique_aliases: list[str] = []
        for alias in sorted(raw_aliases, key=lambda a: (-len(a), a)):
            norm = alias if case_sensitive else alias.casefold()
            if norm not in seen_keys:
                seen_keys.add(norm)
                unique_aliases.append(alias)

        alt = "|".join(re.escape(alias) for alias in unique_aliases)
        prefix = r"(?<![A-Za-z0-9_])"
        suffix = r"(?![A-Za-z0-9_+#])" if ends_alnum else r"(?![A-Za-z0-9_])"
        flags = 0 if case_sensitive else re.IGNORECASE
        pattern = re.compile(f"{prefix}(?:{alt}){suffix}", flags)

        canonicals_by_match: dict[str, tuple[str, ...]] = {}
        for alias in unique_aliases:
            matched_skills = tuple(
                item.canonical
                for item in standard_items
                if any(p.search(alias) for p in item.patterns)
            )
            norm = alias if case_sensitive else alias.casefold()
            canonicals_by_match[norm] = matched_skills

        matchers.append(
            _CombinedAliasMatcher(
                pattern=pattern,
                case_sensitive=case_sensitive,
                canonicals_by_match=canonicals_by_match,
            )
        )

    return tuple(matchers), custom_items


_COMPILED_SKILLS: tuple[_CompiledSkill, ...] = _build_compiled_skills()
_COMBINED_MATCHERS, _CUSTOM_SKILLS = _build_combined_matchers(_COMPILED_SKILLS)
_SKILL_CATEGORY_BY_NAME: dict[str, SkillCategory] = {
    spec.canonical: spec.category for spec in SKILL_TAXONOMY
}
_CANONICAL_BY_EXACT_TAG: dict[str, str] = {}
for _item in _COMPILED_SKILLS:
    for _tag in _item.exact_tags:
        _CANONICAL_BY_EXACT_TAG.setdefault(_tag, _item.canonical)


def get_skill_category(canonical_skill: str) -> SkillCategory | None:
    """Return the taxonomy category for a canonical skill name, if known."""
    return _SKILL_CATEGORY_BY_NAME.get(canonical_skill)


def canonicalize_skill_token(token: str) -> str | None:
    """Map one raw tag/skill token to its canonical skill name, or None if unknown."""
    cleaned = token.strip().casefold()
    if not cleaned:
        return None
    return _CANONICAL_BY_EXACT_TAG.get(cleaned)


def extract_skills(
    *,
    title: str = "",
    description_text: str = "",
    tags: Iterable[str] = (),
    existing_skills: Iterable[str] = (),
) -> list[str]:
    """Extract deduplicated, alias-merged canonical skills from one posting.

    Each skill is counted once per posting and returned in sorted canonical order.
    """
    found: set[str] = set()

    # 1. Exact tag/skill lookups (also resolves ambiguous short names like "Go", "R", "C").
    for raw_token in (*tags, *existing_skills):
        if not raw_token:
            continue
        canonical = canonicalize_skill_token(raw_token)
        if canonical is not None:
            found.add(canonical)

    # 2. Fast combined regex passes for standard aliases, plus custom-guarded skills.
    combined_parts = [part for part in (title, " ".join(tags), description_text) if part]
    haystack = "\n".join(combined_parts)
    if haystack:
        for matcher in _COMBINED_MATCHERS:
            for match in matcher.pattern.finditer(haystack):
                raw = match.group(0)
                lookup = raw if matcher.case_sensitive else raw.casefold()
                found.update(matcher.canonicals_by_match.get(lookup, ()))
        for skill in _CUSTOM_SKILLS:
            if skill.canonical in found:
                continue
            if any(pattern.search(haystack) for pattern in skill.patterns):
                found.add(skill.canonical)

    return sorted(found)
