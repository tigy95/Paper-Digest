import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
import requests

# 1. 환경 변수 및 기본 설정
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
if not GEMINI_API_KEY:
    raise ValueError("GEMINI_API_KEY 환경 변수가 설정되지 않았습니다.")

DAYS_BACK = 7
MAX_PAPERS_PER_SOURCE = 25
MAX_TOTAL_SUMMARIZE = 30  # 주간 최대 요약 편수 (무료 API 한도 보호)
OUTPUT_FILE = "papers.json"

# 검색 키워드 그룹 (심혈관 기능 + 운동/신체활동 + 대상/질환)
CV_TERMS = ["endothelial function", "arterial stiffness", "cardiac function"]
EX_TERMS = ["exercise", "physical activity", "HIIT", "high-intensity interval training"]
POP_TERMS = ["aging", "older adults", "diabetes", "hypertension", "obesity", "metabolic syndrome"]

ALL_KEYWORDS = CV_TERMS + EX_TERMS + POP_TERMS


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]", "", title.lower())


def match_keywords(text: str) -> list[str]:
    lower_text = text.lower()
    return [kw for kw in ALL_KEYWORDS if kw.lower() in lower_text]


def fetch_pubmed(days: int = DAYS_BACK) -> list[dict]:
    """PubMed E-utilities API로 최근 논문 수집"""
    try:
        cv_q = " OR ".join(f'"{t}"[Title/Abstract]' for t in CV_TERMS)
        ex_q = " OR ".join(f'"{t}"[Title/Abstract]' for t in EX_TERMS)
        pop_q = " OR ".join(f'"{t}"[Title/Abstract]' for t in POP_TERMS)
        query = f"({cv_q}) AND ({ex_q} OR {pop_q})"

        esearch_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
        params = {
            "db": "pubmed",
            "term": query,
            "reldate": days,
            "datetype": "pdat",
            "retmax": MAX_PAPERS_PER_SOURCE,
            "retmode": "json",
            "sort": "pub_date",
        }
        res = requests.get(esearch_url, params=params, timeout=30)
        res.raise_for_status()
        pmids = res.json().get("esearchresult", {}).get("idlist", [])
        if not pmids:
            return []

        efetch_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
        fetch_res = requests.get(
            efetch_url,
            params={"db": "pubmed", "id": ",".join(pmids), "retmode": "xml"},
            timeout=30,
        )
        fetch_res.raise_for_status()

        root = ET.fromstring(fetch_res.text)
        papers = []
        for article in root.findall(".//PubmedArticle"):
            pmid = article.findtext(".//MedlineCitation/PMID", default="")
            title_el = article.find(".//ArticleTitle")
            title = "".join(title_el.itertext()).strip() if title_el is not None else ""
            journal = article.findtext(".//Journal/Title", default="PubMed")

            # 발행일 파싱
            pub_date = article.find(".//Journal/JournalIssue/PubDate")
            year = pub_date.findtext("Year", default=str(datetime.now().year)) if pub_date is not None else str(datetime.now().year)
            month = pub_date.findtext("Month", default="01") if pub_date is not None else "01"
            day = pub_date.findtext("Day", default="01") if pub_date is not None else "01"
            date_str = f"{year}-{month}-{day}"

            # 초록 결합
            abstract_parts = ["".join(el.itertext()).strip() for el in article.findall(".//Abstract/AbstractText")]
            abstract = " ".join(p for p in abstract_parts if p)

            # DOI 추출
            doi = ""
            for aid in article.findall(".//ArticleIdList/ArticleId"):
                if aid.attrib.get("IdType") == "doi":
                    doi = aid.text.strip()
                    break

            # 저자 추출 (최대 3명)
            authors = []
            for author in article.findall(".//AuthorList/Author")[:3]:
                last = author.findtext("LastName", default="")
                init = author.findtext("Initials", default="")
                if last:
                    authors.append(f"{last} {init}".strip())

            if title:
                papers.append({
                    "id": f"pmid_{pmid}",
                    "source": "PubMed",
                    "title": title,
                    "authors": ", ".join(authors) + (" et al." if len(authors) == 3 else ""),
                    "journal": journal,
                    "published_date": date_str,
                    "doi": doi,
                    "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                    "abstract": abstract,
                    "keywords": match_keywords(f"{title} {abstract}"),
                })
        return papers
    except Exception as e:
        print(f"[PubMed 수집 오류 - 건너뜀] {e}")
        return []


def reconstruct_openalex_abstract(inverted_index: dict | None) -> str:
    """OpenAlex의 abstract_inverted_index를 일반 문장으로 복원"""
    if not inverted_index:
        return ""
    words = {}
    for word, positions in inverted_index.items():
        for pos in positions:
            words[pos] = word
    return " ".join(words[i] for i in sorted(words.keys()))


def fetch_openalex(days: int = DAYS_BACK) -> list[dict]:
    """OpenAlex API로 SCIE/Scopus/Google Scholar 색인 최신 논문 수집"""
    try:
        since_date = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
        search_query = '("endothelial function" OR "arterial stiffness" OR "cardiac function") AND (exercise OR "physical activity" OR HIIT OR aging OR diabetes OR hypertension OR obesity)'

        url = "https://api.openalex.org/works"
        headers = {
            "User-Agent": "CVPaperDigest/1.0 (mailto:cv-paper-digest@users.noreply.github.com)"
        }
        params = {
            "search": search_query,
            "filter": f"from_publication_date:{since_date},type:article",
            "sort": "publication_date:desc",
            "per-page": MAX_PAPERS_PER_SOURCE,
        }
        res = requests.get(url, params=params, headers=headers, timeout=30)
        res.raise_for_status()

        papers = []
        for item in res.json().get("results", []):
            title = (item.get("title") or "").strip()
            if not title:
                continue
            abstract = reconstruct_openalex_abstract(item.get("abstract_inverted_index"))
            doi_raw = item.get("doi") or ""
            doi = doi_raw.replace("https://doi.org/", "").strip()
            source_info = (item.get("primary_location") or {}).get("source") or {}
            journal = source_info.get("display_name") or "OpenAlex"
            authors = [a.get("author", {}).get("display_name", "") for a in item.get("authorships", [])[:3]]
            authors = [a for a in authors if a]

            papers.append({
                "id": item.get("id", "").split("/")[-1],
                "source": "OpenAlex",
                "title": title,
                "authors": ", ".join(authors) + (" et al." if len(authors) == 3 else ""),
                "journal": journal,
                "published_date": item.get("publication_date") or since_date,
                "doi": doi,
                "url": doi_raw if doi_raw else item.get("id", ""),
                "abstract": abstract,
                "keywords": match_keywords(f"{title} {abstract}"),
            })
        return papers
    except Exception as e:
        print(f"[OpenAlex 수집 오류 - PubMed 결과만 계속 진행] {e}")
        return []


def summarize_with_gemini(paper: dict) -> dict:
    """Gemini 2.5 Flash API를 사용해 논문을 4단계 학술 구조(연구목적·방법론·핵심결과·결론)로 요약"""
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent?key={GEMINI_API_KEY}"

    content_text = (
        f"Title: {paper['title']}\nJournal: {paper['journal']}\nAbstract: {paper['abstract']}"
        if paper["abstract"]
        else f"Title: {paper['title']}\nJournal: {paper['journal']}\nAbstract: (초록 미제공 - 제목 기반으로만 간략 분석)"
    )

    prompt = (
        "당신은 스포츠의학 및 심혈관 운동생리학 전문가입니다. 아래 논문을 읽고 반드시 아래 6개 키를 포함한 JSON 형식으로 한국어 학술 요약을 작성하세요.\n"
        "- korean_title: 자연스러운 한국어 학술 제목\n"
        "- one_line_summary: 표에 표시할 핵심 결론 1문장 (40~70자 내외)\n"
        "- objective: 연구목적 — 본 연구가 규명하고자 한 핵심 가설이나 목적 (1~2문장)\n"
        "- methodology: 연구방법론 — 연구 설계, 대상자 특성(N수·연령·질환 등), 운동/중재 프로토콜, 주요 측정 지표(FMD, PWV, AIx 등) (2문장 내외)\n"
        "- key_results: 핵심 연구결과 — 주요 수치 변화와 통계적 유의성(p-value, % 변화 등)을 포함한 핵심 발견 (2~3문장)\n"
        "- conclusion: 결론 — 연구의 최종 결론 및 임상적·운동생리학적 의의 (1~2문장)\n\n"
        f"{content_text}"
    )

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.2,
        },
    }

    try:
        res = requests.post(endpoint, json=payload, timeout=45)
        res.raise_for_status()
        raw_text = res.json()["candidates"][0]["content"]["parts"][0]["text"]
        return json.loads(raw_text)
    except Exception as e:
        print(f"[요약 실패] {paper['title'][:40]}... -> {e}")
        return {
            "korean_title": paper["title"],
            "one_line_summary": "자동 요약 생성에 실패했습니다. 원문 링크를 확인해 주세요.",
            "objective": "-",
            "methodology": "-",
            "key_results": "-",
            "conclusion": "-",
        }


def main():
    print("1. PubMed 및 OpenAlex에서 최신 논문 수집 중...")
    pubmed_papers = fetch_pubmed(DAYS_BACK)
    openalex_papers = fetch_openalex(DAYS_BACK)
    print(f"   - PubMed: {len(pubmed_papers)}편, OpenAlex: {len(openalex_papers)}편")

    # DOI 및 제목 기준 중복 제거 (PubMed 우선)
    seen_dois = set()
    seen_titles = set()
    unique_papers = []

    for p in pubmed_papers + openalex_papers:
        doi_key = p["doi"].lower() if p["doi"] else ""
        title_key = normalize_title(p["title"])
        if (doi_key and doi_key in seen_dois) or (title_key in seen_titles):
            continue
        if doi_key:
            seen_dois.add(doi_key)
        seen_titles.add(title_key)
        unique_papers.append(p)

    # 최신순 정렬 후 최대 편수 제한
    unique_papers.sort(key=lambda x: x["published_date"], reverse=True)
    target_papers = unique_papers[:MAX_TOTAL_SUMMARIZE]
    print(f"2. 중복 제거 후 총 {len(target_papers)}편 AI 요약 시작...")

    for idx, paper in enumerate(target_papers, start=1):
        print(f"   [{idx}/{len(target_papers)}] 요약 중: {paper['title'][:50]}...")
        paper["ai_summary"] = summarize_with_gemini(paper)
        time.sleep(2)  # 무료 API 분당 요청 한도(RPM) 보호

    kst = timezone(timedelta(hours=9))
    output_data = {
        "updated_at": datetime.now(kst).strftime("%Y-%m-%d %H:%M KST"),
        "period_days": DAYS_BACK,
        "total_count": len(target_papers),
        "papers": target_papers,
    }

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(output_data, f, ensure_ascii=False, indent=2)

    print(f"3. 완료! {OUTPUT_FILE}에 {len(target_papers)}편 저장되었습니다.")


if __name__ == "__main__":
    main()
