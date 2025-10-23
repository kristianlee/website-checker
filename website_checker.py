#!/usr/bin/env python3
"""
Website checker script for crawling a domain, validating links, checking email domains,
and auditing spelling using an English (UK) dictionary where available.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import dataclasses
import datetime as dt
import json
import logging
import re
import sys
import threading
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse, urldefrag

import requests
from bs4 import BeautifulSoup

try:
    import enchant  # type: ignore
except ImportError:  # pragma: no cover - handled at runtime
    enchant = None  # type: ignore

try:
    from spellchecker import SpellChecker
except ImportError:  # pragma: no cover - handled at runtime
    SpellChecker = None  # type: ignore


DEFAULT_HEADERS = {
    "User-Agent": "gf-website-checker/1.0 (+https://github.com/)",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

EMAIL_RE = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.IGNORECASE)
WORD_RE = re.compile(r"[A-Za-z]+(?:['-][A-Za-z]+)*")
VOWELS = set("aeiouy")
NON_HTML_EXTENSIONS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx")


def levenshtein_distance(a: str, b: str) -> int:
    """Compute the Levenshtein distance between two short strings."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    previous_row = list(range(len(b) + 1))
    for i, char_a in enumerate(a, start=1):
        current_row = [i]
        for j, char_b in enumerate(b, start=1):
            insertions = previous_row[j] + 1
            deletions = current_row[j - 1] + 1
            substitutions = previous_row[j - 1] + (char_a != char_b)
            current_row.append(min(insertions, deletions, substitutions))
        previous_row = current_row
    return previous_row[-1]


@dataclasses.dataclass
class LinkIssue:
    url: str
    status_code: Optional[int]
    message: str


@dataclasses.dataclass
class EmailIssue:
    email: str
    issue_type: str
    message: str
    domain: Optional[str] = None
    expected: Optional[str] = None
    distance: Optional[int] = None
    source: Optional[str] = None


@dataclasses.dataclass
class PageReport:
    url: str
    status_code: Optional[int]
    content_type: Optional[str]
    fetch_error: Optional[str]
    broken_links: List[LinkIssue]
    email_issues: List[EmailIssue]
    spelling_errors: List[str]
    internal_links: List[str]
    external_links: List[str]


class UKSpellChecker:
    """Spell checking that prefers dedicated UK dictionaries with graceful fallbacks."""

    def __init__(self, custom_words: Optional[Iterable[str]] = None) -> None:
        words = [word.strip() for word in (custom_words or []) if word.strip()]
        self._custom_lower: Set[str] = {word.lower() for word in words}
        self._backend: str
        self.language: str
        self._enchant_dict = None
        self._checker = None

        if enchant is not None:
            for lang in ("en_GB", "en-GB", "en_GB-large", "en_GB-oed"):
                try:
                    self._enchant_dict = enchant.Dict(lang)  # type: ignore[attr-defined]
                    self._backend = "enchant"
                    self.language = lang
                    for word in words:
                        try:
                            self._enchant_dict.add(word)
                            self._enchant_dict.add(word.lower())
                            self._enchant_dict.add(word.capitalize())
                        except Exception:
                            continue
                    logging.debug("Spell checker initialised with enchant dictionary %s", lang)
                    return
                except Exception:
                    continue

        if SpellChecker is None:
            raise RuntimeError(
                "No UK dictionary available. Install 'pyenchant' (recommended) or 'pyspellchecker'."
            )
        preferred_languages = ("en_GB", "en-GB", "en_gb", "en")
        last_error: Optional[Exception] = None
        for lang in preferred_languages:
            try:
                self._checker = SpellChecker(language=lang)
                self.language = lang
                self._checker.word_frequency.load_words(self._custom_lower)
                self._backend = "pyspellchecker"
                logging.debug("Spell checker initialised with pyspellchecker language %s", lang)
                return
            except Exception as exc:  # pragma: no cover - depends on environment
                last_error = exc
        raise RuntimeError(f"Unable to load English dictionary: {last_error}")

    def _check_with_backend(self, word: str) -> bool:
        if not word:
            return False
        if word.lower() in self._custom_lower:
            return True
        if self._backend == "enchant" and self._enchant_dict is not None:
            if self._enchant_dict.check(word):
                return True
            lower = word.lower()
            if word != lower and self._enchant_dict.check(lower):
                return True
            if lower.endswith("'s") and self._enchant_dict.check(lower[:-2]):
                return True
            if lower.endswith("s'") and self._enchant_dict.check(lower[:-2]):
                return True
            return False
        assert self._checker is not None
        lower = word.lower()
        if lower in self._custom_lower:
            return True
        return not self._checker.unknown([lower])

    def _looks_like_slug_part(self, token: str) -> bool:
        lower = token.lower()
        if not lower.isalpha():
            return False
        if len(lower) <= 1 or len(lower) > 10:
            return False
        if self._check_with_backend(token):
            return False
        vowel_count = sum(1 for ch in lower if ch in VOWELS)
        return vowel_count <= 1

    def find_misspellings(self, text: str) -> List[str]:
        words = WORD_RE.findall(text)
        if not words:
            return []

        canonical_map: Dict[str, str] = {}
        for word in words:
            canonical = word.lower()
            if len(canonical) <= 1 or canonical in canonical_map:
                continue
            canonical_map[canonical] = word

        if not canonical_map:
            return []

        misspelled: List[str] = []
        for canonical, sample in canonical_map.items():
            if canonical in self._custom_lower:
                continue
            sample_lower = sample.lower()
            if sample_lower in {"ve", "ll", "re", "d", "m"}:
                continue
            if not any(ch in VOWELS for ch in sample_lower):
                continue
            if any(char.isdigit() for char in sample):
                continue
            if "." in sample or "/" in sample or sample.startswith("http"):
                continue
            if sample.isupper() and len(sample) > 1:
                continue
            if self._check_with_backend(sample):
                continue
            if sample_lower != sample and self._check_with_backend(sample_lower):
                continue
            if sample.endswith("'s") and self._check_with_backend(sample[:-2]):
                continue
            if sample.endswith("'") and self._check_with_backend(sample[:-1]):
                continue
            if "-" in sample:
                parts = [part for part in sample.split("-") if part]
                invalid_part = False
                for part in parts:
                    if self._check_with_backend(part):
                        continue
                    lower_part = part.lower()
                    if lower_part != part and self._check_with_backend(lower_part):
                        continue
                    if self._looks_like_slug_part(part):
                        continue
                    invalid_part = True
                    break
                if not invalid_part:
                    continue
            if "'" in sample:
                parts = [part for part in sample.split("'") if part]
                if parts and all(self._check_with_backend(part) for part in parts):
                    continue
            misspelled.append(sample)
        return sorted(misspelled)


class WebsiteChecker:
    def __init__(
        self,
        base_url: str,
        *,
        max_pages: int = 200,
        max_workers: int = 8,
        expected_email_domain: Optional[str] = None,
        timeout: float = 10.0,
        ignore_urls: Optional[Iterable[str]] = None,
        spelling_exceptions: Optional[Iterable[str]] = None,
    ) -> None:
        parsed = urlparse(base_url)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("Base URL must include http or https scheme.")
        self.base_url = self._normalize_url(base_url, base_url)
        if not self.base_url:
            raise ValueError("Unable to normalise base URL.")
        self.root_netloc = urlparse(self.base_url).netloc
        self.max_pages = max_pages
        self.max_workers = max_workers
        self.expected_email_domain = (
            expected_email_domain.lower() if expected_email_domain else None
        )
        self.timeout = timeout
        self.ignore_patterns = tuple(ignore_urls or ())
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        self.spell_checker: Optional[UKSpellChecker] = None
        if SpellChecker is not None or enchant is not None:
            try:
                self.spell_checker = UKSpellChecker(spelling_exceptions)
            except RuntimeError as exc:
                logging.warning("Spell checker disabled: %s", exc)
        self._link_status_cache: Dict[str, Tuple[Optional[int], Optional[str]]] = {}
        self._link_cache_lock = threading.Lock()
        self._skip_extensions = NON_HTML_EXTENSIONS
        if self._is_crawlable(self.base_url) and not self._should_ignore(self.base_url):
            self.discovered_internal = {self.base_url}
        else:
            self.discovered_internal = set()
        self.pages_scanned: int = 0

    def crawl(self) -> List[PageReport]:
        results: List[PageReport] = []
        queue = collections.deque([self.base_url])
        visited: Set[str] = set()

        while queue and len(visited) < self.max_pages:
            current = queue.popleft()
            if current in visited:
                continue
            if self._should_ignore(current):
                continue
            logging.info("Fetching %s", current)
            report = self._audit_page(current)
            results.append(report)
            visited.add(current)
            for link in report.internal_links:
                if not self._is_crawlable(link) or self._should_ignore(link):
                    continue
                if link not in visited and link not in queue:
                    queue.append(link)
        self.pages_scanned = len(results)
        return results

    def _should_ignore(self, url: str) -> bool:
        return any(pattern in url for pattern in self.ignore_patterns)

    def _audit_page(self, url: str) -> PageReport:
        try:
            response = self.session.get(url, timeout=self.timeout)
            status_code = response.status_code
            content_type = response.headers.get("Content-Type", "")
            response.raise_for_status()
        except requests.RequestException as exc:
            logging.warning("Failed to fetch %s: %s", url, exc)
            return PageReport(
                url=url,
                status_code=getattr(exc.response, "status_code", None),
                content_type=getattr(exc.response, "headers", {}).get("Content-Type")
                if getattr(exc, "response", None)
                else None,
                fetch_error=str(exc),
                broken_links=[],
                email_issues=[],
                spelling_errors=[],
                internal_links=[],
                external_links=[],
            )

        if content_type and "html" not in content_type.lower():
            return PageReport(
                url=url,
                status_code=status_code,
                content_type=content_type,
                fetch_error=None,
                broken_links=[],
                email_issues=[],
                spelling_errors=[],
                internal_links=[],
                external_links=[],
            )

        html = response.text
        soup = BeautifulSoup(html, "html.parser")
        for element in soup(["script", "style", "noscript"]):
            element.decompose()

        links = self._extract_links(soup, url)
        link_issues = self._validate_links(links)

        emails = self._extract_emails(soup, html)
        email_issues = self._validate_emails(emails)

        spelling_errors = (
            self.spell_checker.find_misspellings(soup.get_text(separator=" ", strip=True))
            if self.spell_checker
            else []
        )

        internal_links = sorted(
            {link for link in links if self._is_internal(link)}, key=str.lower
        )
        external_links = sorted(
            {link for link in links if not self._is_internal(link)}, key=str.lower
        )
        self.discovered_internal.update(
            link
            for link in internal_links
            if self._is_crawlable(link) and not self._should_ignore(link)
        )

        return PageReport(
            url=url,
            status_code=status_code,
            content_type=content_type,
            fetch_error=None,
            broken_links=link_issues,
            email_issues=email_issues,
            spelling_errors=spelling_errors,
            internal_links=internal_links,
            external_links=external_links,
        )

    def _normalize_url(self, href: str, base: str) -> Optional[str]:
        if not href:
            return None
        href = href.strip()
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            return None
        absolute = urljoin(base, href)
        absolute, _fragment = urldefrag(absolute)
        parsed = urlparse(absolute)
        if parsed.scheme not in {"http", "https"}:
            return None
        return absolute

    def _extract_links(self, soup: BeautifulSoup, page_url: str) -> Set[str]:
        links: Set[str] = set()
        for tag in soup.find_all("a", href=True):
            normalized = self._normalize_url(tag["href"], page_url)
            if normalized:
                links.add(normalized)
        return links

    def _extract_emails(self, soup: BeautifulSoup, html: str) -> Set[Tuple[str, Optional[str]]]:
        emails: Set[Tuple[str, Optional[str]]] = set()
        for tag in soup.find_all(href=True):
            href = tag["href"]
            if href.startswith("mailto:"):
                email = href[len("mailto:") :].split("?")[0].strip()
                emails.add((email.lower(), href))
        emails.update((match.group(0).lower(), None) for match in EMAIL_RE.finditer(html))
        return emails

    def _is_internal(self, url: str) -> bool:
        return urlparse(url).netloc == self.root_netloc

    def _has_skip_extension(self, url: str) -> bool:
        path = urlparse(url).path.lower()
        return any(path.endswith(ext) for ext in self._skip_extensions)

    def _is_crawlable(self, url: str) -> bool:
        return self._is_internal(url) and not self._has_skip_extension(url)

    def _validate_links(self, links: Set[str]) -> List[LinkIssue]:
        issues: List[LinkIssue] = []
        if not links:
            return issues

        def worker(link: str) -> Tuple[str, Optional[int], Optional[str]]:
            status_code, message = self._get_link_status(link)
            return link, status_code, message

        with concurrent.futures.ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            futures = {pool.submit(worker, link): link for link in links}
            for future in concurrent.futures.as_completed(futures):
                link, status_code, message = future.result()
                if status_code is None or (status_code >= 400):
                    issues.append(
                        LinkIssue(url=link, status_code=status_code, message=message or "")
                    )
        issues.sort(key=lambda issue: issue.url.lower())
        return issues

    def _get_link_status(self, link: str) -> Tuple[Optional[int], Optional[str]]:
        with self._link_cache_lock:
            if link in self._link_status_cache:
                return self._link_status_cache[link]

        def attempt(method: str) -> Tuple[Optional[int], Optional[str]]:
            try:
                response = self.session.request(
                    method, link, timeout=self.timeout, allow_redirects=True
                )
                return response.status_code, response.reason
            except requests.RequestException as exc:
                return None, str(exc)

        status_code, message = attempt("HEAD")
        if status_code is None or status_code >= 400 or status_code == 405:
            status_code, message = attempt("GET")

        with self._link_cache_lock:
            self._link_status_cache[link] = (status_code, message)
        return status_code, message

    def _validate_emails(
        self, emails: Iterable[Tuple[str, Optional[str]]]
    ) -> List[EmailIssue]:
        issues: List[EmailIssue] = []
        seen: Set[Tuple[str, Optional[str]]] = set()
        for email, source in emails:
            key = (email, source)
            if key in seen:
                continue
            seen.add(key)
            normalised_email = email.strip()
            if not normalised_email or "@" not in normalised_email:
                issues.append(
                    EmailIssue(
                        email=normalised_email,
                        issue_type="missing_address",
                        message="mailto link missing email address",
                        source=source,
                    )
                )
                continue
            if not self.expected_email_domain:
                continue
            domain = normalised_email.rsplit("@", 1)[-1]
            if domain == self.expected_email_domain:
                continue
            distance = levenshtein_distance(domain, self.expected_email_domain)
            issues.append(
                EmailIssue(
                    email=normalised_email,
                    issue_type="domain_mismatch",
                    message="Email domain mismatches expected pattern",
                    domain=domain,
                    expected=self.expected_email_domain,
                    distance=distance,
                    source=source,
                )
            )
        issues.sort(key=lambda issue: (issue.issue_type, issue.email or issue.source or ""))
        return issues

    @property
    def pages_discovered(self) -> int:
        return len(self.discovered_internal)


def summarise_reports(
    reports: List[PageReport],
    *,
    pages_discovered: int,
    max_pages: int,
) -> Dict[str, float]:
    broken_links = sum(len(report.broken_links) for report in reports)
    email_issues = sum(len(report.email_issues) for report in reports)
    spelling_errors = sum(len(report.spelling_errors) for report in reports)
    failed_pages = sum(1 for report in reports if report.fetch_error)
    pages_scanned = len(reports)
    coverage = 0.0
    if pages_discovered:
        coverage = (pages_scanned / pages_discovered) * 100
    return {
        "pages_scanned": pages_scanned,
        "pages_discovered": pages_discovered,
        "coverage_percent": coverage,
        "max_pages": max_pages,
        "broken_links": broken_links,
        "email_issues": email_issues,
        "spelling_errors": spelling_errors,
        "failed_pages": failed_pages,
    }


def load_wordlist(path: Optional[Path]) -> List[str]:
    if not path:
        return []
    words: List[str] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                word = line.strip()
                if word and not word.startswith("#"):
                    words.append(word)
    except FileNotFoundError:
        logging.debug("List file %s not found; continuing without it.", path)
    return words


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Audit a website for content issues.")
    parser.add_argument("base_url", help="Top-level URL to crawl, e.g. https://example.com")
    parser.add_argument(
        "--expected-email-domain",
        help="Expected domain for email addresses, e.g. domain.example.com",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=200,
        help="Maximum number of pages to crawl (default: 200).",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=8,
        help="Number of concurrent workers for link checking (default: 8).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Request timeout in seconds (default: 10).",
    )
    parser.add_argument(
        "--ignore-url",
        action="append",
        dest="ignore_urls",
        default=[],
        help="Substring pattern to skip specific URLs. Can be repeated.",
    )
    parser.add_argument(
        "--ignore-url-file",
        type=Path,
        default=Path("ignore_urls.txt"),
        help=(
            "Path to newline separated URL patterns to ignore "
            "(default: ignore_urls.txt)."
        ),
    )
    parser.add_argument(
        "--spelling-exceptions",
        "--ignore-words",
        dest="spelling_exceptions",
        type=Path,
        default=Path("spelling_exceptions.txt"),
        help=(
            "Path to newline separated words to ignore during spell checking "
            "(default: spelling_exceptions.txt)."
        ),
    )
    parser.add_argument(
        "--human-output",
        type=Path,
        help="Optional path to write a human-readable issue report.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Optional path to write the JSON report.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging level (default: INFO).",
    )
    return parser.parse_args(argv)


def build_output_payload(
    reports: List[PageReport],
    summary: Dict[str, float],
) -> Dict[str, object]:
    pages_payload = []
    for report in reports:
        pages_payload.append(
            {
                "url": report.url,
                "status_code": report.status_code,
                "content_type": report.content_type,
                "fetch_error": report.fetch_error,
                "broken_links": [
                    {
                        "url": issue.url,
                        "status_code": issue.status_code,
                        "message": issue.message,
                    }
                    for issue in report.broken_links
                ],
                "email_issues": [
                    {
                        "email": issue.email,
                        "issue_type": issue.issue_type,
                        "message": issue.message,
                        "domain": issue.domain,
                        "expected": issue.expected,
                        "distance": issue.distance,
                        "source": issue.source,
                    }
                    for issue in report.email_issues
                ],
                "spelling_errors": report.spelling_errors,
                "internal_links": report.internal_links,
                "external_links": report.external_links,
            }
        )
    return {
        "generated_at": dt.datetime.now(dt.UTC).isoformat(),
        "summary": summary,
        "pages": pages_payload,
    }


def build_human_report(reports: List[PageReport], summary: Dict[str, float]) -> str:
    coverage_line = (
        f"Coverage: {summary['pages_scanned']}/{summary['pages_discovered']} "
        f"({summary['coverage_percent']:.1f}% of discovered, max-pages {summary['max_pages']})"
        if summary['pages_discovered']
        else "Coverage: 0/0 (0.0% of discovered)"
    )
    lines: List[str] = [
        "Website audit summary",
        f"Pages discovered: {summary['pages_discovered']}",
        f"Pages scanned: {summary['pages_scanned']}",
        coverage_line,
        f"Broken links: {summary['broken_links']}",
        f"Email issues: {summary['email_issues']}",
        f"Spelling errors: {summary['spelling_errors']}",
        f"Failed pages: {summary['failed_pages']}",
    ]
    recorded_issue = False
    for report in reports:
        issue_lines: List[str] = []
        if report.fetch_error:
            issue_lines.append(f"  Fetch error: {report.fetch_error}")
        if report.broken_links:
            link_lines = [
                f"    - {issue.url} (status {issue.status_code or 'unknown'}; {issue.message})"
                for issue in report.broken_links
            ]
            issue_lines.append("  Broken links:\n" + "\n".join(link_lines))
        if report.email_issues:
            email_lines = [
                (
                    f"    - Missing email address in link {issue.source or '(unknown link)'}"
                    if issue.issue_type == "missing_address"
                    else (
                        f"    - {issue.email} (found domain {issue.domain}; "
                        f"expected {issue.expected}; distance {issue.distance})"
                    )
                )
                for issue in report.email_issues
            ]
            issue_lines.append("  Email issues:\n" + "\n".join(email_lines))
        if report.spelling_errors:
            errors = ", ".join(sorted(report.spelling_errors))
            issue_lines.append(f"  Spelling: {errors}")
        if issue_lines:
            recorded_issue = True
            lines.append("")
            lines.append(report.url)
            lines.extend(issue_lines)
    if not recorded_issue:
        lines.append("")
        lines.append("No issues detected.")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper()),
        format="%(levelname)s %(message)s",
    )
    spelling_exceptions = load_wordlist(args.spelling_exceptions)
    ignore_url_patterns = list(args.ignore_urls)
    ignore_url_patterns.extend(load_wordlist(args.ignore_url_file))
    if enchant is None and SpellChecker is None:
        logging.warning(
            "No spell checking backend installed; install 'pyenchant' for UK dictionaries "
            "or 'pyspellchecker' as a fallback."
        )
    checker = WebsiteChecker(
        args.base_url,
        max_pages=args.max_pages,
        max_workers=args.max_workers,
        expected_email_domain=args.expected_email_domain,
        timeout=args.timeout,
        ignore_urls=ignore_url_patterns,
        spelling_exceptions=spelling_exceptions,
    )
    try:
        reports = checker.crawl()
    except Exception as exc:
        logging.error("Fatal error while crawling: %s", exc)
        return 1

    summary = summarise_reports(
        reports,
        pages_discovered=checker.pages_discovered,
        max_pages=args.max_pages,
    )
    logging.info(
        "Discovered %(pages_discovered)d pages; scanned %(pages_scanned)d (limit %(max_pages)d | "
        "coverage %(coverage_percent).1f%%). Broken links %(broken_links)d | "
        "email issues %(email_issues)d | spelling errors %(spelling_errors)d | failed %(failed_pages)d",
        summary,
    )

    payload = build_output_payload(reports, summary)

    human_report = build_human_report(reports, summary)
    print(human_report)
    if args.human_output:
        with args.human_output.open("w", encoding="utf-8") as handle:
            handle.write(human_report)
        logging.info("Human-readable report written to %s", args.human_output)

    if args.output:
        if str(args.output) == "-":
            json.dump(payload, sys.stdout, indent=2)
            sys.stdout.write("\n")
        else:
            with args.output.open("w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
            logging.info("JSON report written to %s", args.output)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
