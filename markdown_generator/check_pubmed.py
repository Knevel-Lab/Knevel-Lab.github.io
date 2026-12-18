"""Find PubMed papers absent from the current Jekyll publication collection.

Write a review report and new Markdown drafts to a separate output directory.
With --apply, add verified new papers to the website collection. Uses only
Python's standard library.
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime
from difflib import SequenceMatcher
from pathlib import Path

from generate_site_content import frontmatter_block, parse_frontmatter

ROOT = Path(__file__).resolve().parents[1]
QUERY = "(Knevel R[Author]) NOT ((oral[All Fields]) OR (dental[All Fields]))"
BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
TOOL = "KnevelLabPublicationCheck"
RACHEL_ORCID = "0000-0002-7494-3023"


def request(endpoint: str, **params: str) -> bytes:
    url = BASE + endpoint + ".fcgi?" + urllib.parse.urlencode(
        {"db": "pubmed", "tool": TOOL, **params}
    )
    for attempt in range(3):
        time.sleep(0.4)  # Below NCBI's unauthenticated request rate limit.
        try:
            req = urllib.request.Request(url, headers={"User-Agent": TOOL + "/1.0"})
            with urllib.request.urlopen(req, timeout=30) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise
            delay = error.headers.get("Retry-After", "")
            time.sleep(min(int(delay), 60) if delay.isdigit() else 2 ** attempt)
        except (urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
    raise RuntimeError("PubMed request failed")


def search_pmids() -> list[str]:
    result = json.loads(request("esearch", term=QUERY, sort="pub_date",
                                retmode="json", retmax="10000"))["esearchresult"]
    ids = result["idlist"]
    if result.get("errorlist") or int(result["count"]) != len(ids):
        raise RuntimeError("PubMed search was incomplete; no drafts generated.")
    if len(set(ids)) != len(ids) or any(not item.isdigit() for item in ids):
        raise RuntimeError("Unexpected PubMed search identifiers.")
    return ids


def element_text(node: ET.Element | None) -> str:
    return " ".join("".join(node.itertext()).split()) if node is not None else ""


def title_key(title: str) -> str:
    title = html.unescape(title).replace(r'\"', '"')
    title = unicodedata.normalize("NFKC", title).casefold()
    return "".join(char for char in title if char.isalnum())


def doi_key(value: str) -> str:
    value = urllib.parse.unquote(html.unescape(value)).strip()
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value, flags=re.I)
    return value.rstrip(".,;").casefold() if re.fullmatch(r"10\.\d{4,9}/\S+", value) else ""


def pmids_in(value: str) -> set[str]:
    return set(re.findall(r"(?:PMID\s*[:=]?\s*|pubmed\.ncbi\.nlm\.nih\.gov/|ncbi\.nlm\.nih\.gov/pubmed/)(\d+)", value, re.I))


@dataclass(frozen=True)
class Existing:
    path: Path
    title: str
    dois: frozenset[str]
    pmids: frozenset[str]


def load_existing(directory: Path) -> list[Existing]:
    if not directory.is_dir():
        raise ValueError(f"Publication collection missing: {directory}")
    entries = []
    for path in sorted(directory.glob("*.md")):
        doc = parse_frontmatter(path)
        fields = doc.frontmatter
        if not fields.get("title"):
            raise ValueError(f"Missing publication title: {path.name}")
        title = fields["title"]
        links = [fields.get(key, "") for key in ("doi", "paperurl", "url")]
        dois = {doi_key(link) for link in links} - {""}
        # Only the citation and explicit DOI/PMID fields are identifiers;
        # references inside an abstract may belong to a different paper.
        citation = html.unescape(fields.get("citation", ""))
        dois.update(doi_key(match) for match in re.findall(
            r"\bdoi:\s*(10\.\d{4,9}/[^\s<>\"']+)", citation, re.I))
        dois.discard("")
        pmids = pmids_in(" ".join(links))
        for key in ("pmid", "pubmed_id"):
            if fields.get(key, "").isdigit():
                pmids.add(fields[key])
        # Legacy records store the PMID in a short identifier-only excerpt.
        excerpt = fields.get("excerpt", "")
        if re.match(r"^\s*(?:DOI|PMID|PMCID)\s*:", excerpt, re.I):
            pmids.update(pmids_in(excerpt))
        entries.append(Existing(path, title, frozenset(dois), frozenset(pmids)))
    return entries


def publication_date(article: ET.Element) -> tuple[str, str]:
    pub = article.find("MedlineCitation/Article/Journal/JournalIssue/PubDate")
    if pub is None:
        pub = article.find("MedlineCitation/Article/ArticleDate")
    if pub is None:
        return "", ""
    year = pub.findtext("Year", "")
    month = pub.findtext("Month", "")
    day = pub.findtext("Day", "")
    if not year:
        medline = pub.findtext("MedlineDate", "")
        match = re.match(r"(\d{4})(?:\s+([A-Za-z]{3}))?", medline)
        if match:
            year, month = match.group(1), match.group(2) or ""
    if not year.isdigit() or len(year) != 4:
        return "", ""
    if month:
        try:
            month_number = int(month) if month.isdigit() else datetime.strptime(month[:3], "%b").month
            actual = date(int(year), month_number, int(day) if day.isdigit() else 1)
            display = actual.strftime("%Y %b") + (f" {actual.day}" if day.isdigit() else "")
            return actual.isoformat(), display
        except ValueError:
            pass
    return f"{year}-01-01", year


def author_identity(content: ET.Element) -> str:
    for author in content.findall("AuthorList/Author"):
        if author.findtext("LastName", "").casefold() != "knevel":
            continue
        orcids = [element_text(node).removeprefix("https://orcid.org/").removeprefix("http://orcid.org/")
                  for node in author.findall("Identifier") if node.get("Source", "").casefold() == "orcid"]
        if RACHEL_ORCID in orcids:
            return "ORCID"
        if orcids:
            continue
        first_name = author.findtext("ForeName", "").casefold().split()
        if first_name and first_name[0] == "rachel":
            return "full name"
        if any("r.knevel@lumc.nl" in element_text(node).casefold()
               for node in author.findall("AffiliationInfo/Affiliation")):
            return "institutional email"
    return "unverified"


def parse_article(article: ET.Element) -> dict[str, str]:
    citation = article.find("MedlineCitation")
    if citation is None:
        raise ValueError("Invalid PubMed article")
    pmid = citation.findtext("PMID", "")
    content = citation.find("Article")
    if content is None:
        raise ValueError(f"Missing article for PMID {pmid}")
    title = element_text(content.find("ArticleTitle"))
    journal = content.findtext("Journal/ISOAbbreviation") or content.findtext("Journal/Title") or ""
    authors = []
    for author in content.findall("AuthorList/Author"):
        name = author.findtext("CollectiveName") or " ".join(
            part for part in (author.findtext("LastName"), author.findtext("Initials"),
                              author.findtext("Suffix")) if part)
        if name:
            authors.append(name)
    doi = next((element_text(item) for item in article.findall("PubmedData/ArticleIdList/ArticleId")
                if item.get("IdType") == "doi"), "")
    if not doi:
        doi = next((element_text(item) for item in content.findall("ELocationID")
                    if item.get("EIdType") == "doi" and item.get("ValidYN") != "N"), "")
    published, display = publication_date(article)
    volume = content.findtext("Journal/JournalIssue/Volume", "")
    issue = content.findtext("Journal/JournalIssue/Issue", "")
    pages = content.findtext("Pagination/MedlinePgn", "")
    details = volume + (f"({issue})" if issue else "") + (f":{pages}" if pages else "")
    return {
        "pmid": pmid, "doi": doi if doi_key(doi) else "", "title": title,
        "date": published, "date_display": display, "venue": journal,
        "authors": ", ".join(authors), "details": details,
        "author_identity": author_identity(content),
    }


def fetch_articles(ids: list[str]) -> list[dict[str, str]]:
    articles = {}
    for start in range(0, len(ids), 100):
        batch = ids[start:start + 100]
        root = ET.fromstring(request("efetch", id=",".join(batch), retmode="xml"))
        for article in root.findall("PubmedArticle"):
            row = parse_article(article)
            if row["pmid"] not in batch or row["pmid"] in articles:
                raise RuntimeError("Unexpected or duplicate EFetch PMID.")
            articles[row["pmid"]] = row
        # A book or another unexpected record type must stay visible for review.
        for article in root.findall("PubmedBookArticle"):
            pmid = article.findtext("BookDocument/PMID", "")
            if pmid not in batch or pmid in articles:
                raise RuntimeError("Unexpected PubMed book PMID.")
            articles[pmid] = {"pmid": pmid, "title": element_text(article.find("BookDocument/ArticleTitle")),
                              "doi": "", "date": "", "date_display": "", "venue": "",
                              "authors": "", "details": "", "author_identity": "unverified"}
    if set(articles) != set(ids):
        raise RuntimeError("EFetch did not return every requested PMID; no drafts generated.")
    return [articles[pmid] for pmid in ids]


def classify(row: dict[str, str], existing: list[Existing]) -> tuple[str, str, str]:
    doi = doi_key(row["doi"])
    pmid = row["pmid"]
    key = title_key(row["title"])
    matches = []
    for entry in existing:
        reasons = []
        if pmid in entry.pmids:
            reasons.append("PMID")
        if doi and doi in entry.dois:
            reasons.append("DOI")
        if key and key == title_key(entry.title):
            reasons.append("title")
        if reasons:
            matches.append((entry, reasons))
    if matches:
        paths = "; ".join(entry.path.name for entry, _ in matches)
        reasons = "; ".join("+".join(reasons) for _, reasons in matches)
        if len(matches) > 1:
            return "review", paths, "Multiple existing files: " + reasons
        entry, methods = matches[0]
        if (doi and entry.dois and doi not in entry.dois) or (entry.pmids and pmid not in entry.pmids):
            return "review", paths, "Identifier conflict: " + reasons
        return "existing", paths, reasons
    if key:
        # An explicitly labelled correction is a separate publication from its original.
        correction = re.compile(r"^(?:corrigendum|erratum|correction|retraction)\b", re.I)
        similar = [entry.path.name for entry in existing
                   if bool(correction.match(row["title"])) == bool(correction.match(entry.title))
                   and len(key) >= 30 and SequenceMatcher(None, key, title_key(entry.title)).ratio() >= 0.94]
        if similar:
            return "review", "; ".join(similar), "Similar title"
    if not all(row[field] for field in ("title", "date", "venue", "authors")):
        return "review", "", "Incomplete bibliographic metadata"
    if row.get("author_identity", "unverified") == "unverified":
        return "review", "", "Rachel Knevel identity unverified"
    return "new", "", ""


def render(row: dict[str, str]) -> tuple[str, str]:
    pmid = row["pmid"]
    stem = f'{row["date"]}-pubmed-{pmid}'
    url = "https://pubmed.ncbi.nlm.nih.gov/" + pmid + "/"
    paperurl = "https://doi.org/" + urllib.parse.quote(row["doi"], safe="/") if row["doi"] else url
    citation_title = html.escape(row["title"].rstrip("."))
    citation = (f'{html.escape(row["authors"])}. ({row["date"][:4]}) '
                f'{citation_title}. <i>{html.escape(row["venue"])}</i>')
    if row["details"]:
        citation += " " + html.escape(row["details"])
    if row["doi"]:
        citation += ". doi: " + html.escape(row["doi"])
    frontmatter = frontmatter_block({
        "title": row["title"], "collection": "publications", "category": "manuscripts",
        "permalink": "/publication/" + stem, "date": row["date"],
        "date_display": row["date_display"], "venue": row["venue"],
        "paperurl": paperurl, "pubmed_id": pmid, "doi": row["doi"], "citation": citation,
    })
    return stem + ".md", frontmatter + f"\n\n[View on PubMed]({url})\n\nRecommended citation: {citation}\n"


def review(articles: list[dict[str, str]], existing: list[Existing]) -> tuple[list[dict[str, str]], dict[str, str]]:
    known = list(existing)
    report = []
    drafts = {}
    for row in articles:
        status, match, reason = classify(row, known)
        filename = ""
        if status == "new":
            filename, content = render(row)
            if filename in drafts or any(entry.path.name == filename for entry in known):
                raise ValueError(f"Draft filename collision: {filename}")
            drafts[filename] = content
            known.append(Existing(Path(filename), row["title"],
                                  frozenset({doi_key(row["doi"])} - {""}),
                                  frozenset({row["pmid"]})))
        report.append({**row, "status": status, "matched_files": match,
                       "reason": reason, "draft_file": filename})
    return report, drafts


def write_new_file(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    temporary.rename(path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publications", type=Path, default=ROOT / "_publications")
    parser.add_argument("--output-dir", type=Path, required=True,
                        help="New directory for report and draft Markdown, outside the publication collection.")
    parser.add_argument("--apply", action="store_true", help="Add verified new publications to the collection.")
    args = parser.parse_args()
    output = args.output_dir.resolve()
    collection = args.publications.resolve()
    if output == collection or collection in output.parents or output.exists():
        parser.error("--output-dir must be a new directory outside the publication collection")
    existing = load_existing(collection)
    articles = fetch_articles(search_pmids())
    report, drafts = review(articles, existing)
    output.mkdir(parents=True, exist_ok=False)
    (output / "_publications").mkdir()
    for filename, content in drafts.items():
        write_new_file(output / "_publications" / filename, content)
    columns = ["status", "pmid", "doi", "date", "title", "venue", "authors",
               "date_display", "details", "author_identity", "matched_files", "reason", "draft_file"]
    from io import StringIO
    buffer = StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, delimiter="\t")
    writer.writeheader()
    writer.writerows(report)
    write_new_file(output / "comparison.tsv", buffer.getvalue())
    counts = {status: sum(row["status"] == status for row in report)
              for status in ("existing", "review", "new")}
    if args.apply:
        for filename, content in drafts.items():
            target = collection / filename
            if target.exists():
                raise FileExistsError(target)
            write_new_file(target, content)
    summary = {"query": QUERY, "checked_at": datetime.now().astimezone().isoformat(),
               "existing_files": len(existing), "pubmed_hits": len(articles), **counts,
               "applied": len(drafts) if args.apply else 0}
    write_new_file(output / "summary.json", json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, ensure_ascii=False))
    print(f"Review report and drafts: {output}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError, ET.ParseError) as error:
        print(f"PubMed check failed: {error}", file=sys.stderr)
        sys.exit(1)

