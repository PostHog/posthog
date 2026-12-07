API_ROOT = "https://api.semanticscholar.org/graph"
API_DOCS_URL = "https://api.semanticscholar.org/api-docs/graph"
MAX_PAPERS = 10_000_000
ENDPOINTS = ("papers", "citations", "references", "paper_authors", "patents", "patent_citations")
PAPER_FIELDS = (
    "paperId,corpusId,externalIds,url,title,abstract,venue,year,publicationDate,"
    "referenceCount,citationCount,influentialCitationCount,isOpenAccess,openAccessPdf,"
    "fieldsOfStudy,s2FieldsOfStudy,publicationTypes,journal,authors"
)
EDGE_FIELDS = "paperId,title,year,publicationDate,authors,contexts,intents,isInfluential"
AUTHOR_FIELDS = "authorId,externalIds,url,name,affiliations,homepage,paperCount,citationCount,hIndex"
# Search summaries omit claims and briefSummary, so only the patent detail route returns them.
PATENT_FIELDS = (
    "ucid,office,docNumber,kind,stage,docType,applicationNumber,applicationKey,applicationUcids,preferredUcid,"
    "corpusId,filingDate,filingYear,publicationDate,publicationYear,assignees,applicants,inventors,"
    "inventorCountries,cpcCodes,title,abstract,claimCount,specificationChars,citedPaperCorpusIds,citedUcids,"
    "citedPatentCount,citedApplicationCount,citedForeignCount,citedNplCount,citedNplResolvedCount,source,indexedAt"
)
PATENT_PAGE_SIZE = 100
# The patent routes reject an offset above 1,000, so a request series ends after the page at offset 1,000.
MAX_PATENT_RESULTS = 1_100
RELATED_PAPER_FIELDS = {"citations": "citingPaper", "references": "citedPaper"}
CHILD_PATHS = {
    "citations": "paper/{paper_id}/citations",
    "references": "paper/{paper_id}/references",
    "paper_authors": "paper/{paper_id}/authors",
    "patent_citations": "patent/outbound-citations/{paper_id}",
}
CHILD_FIELDS = {
    "citations": EDGE_FIELDS,
    "references": EDGE_FIELDS,
    "paper_authors": AUTHOR_FIELDS,
    "patent_citations": PATENT_FIELDS,
}
PRIMARY_KEYS = {
    "papers": ["paperId"],
    "citations": ["paper_id", "related_paper_id"],
    "references": ["paper_id", "related_paper_id"],
    "paper_authors": ["paper_id", "authorId"],
    "patents": ["ucid"],
    "patent_citations": ["paper_id", "ucid"],
}
AUTH_ERROR = "Semantic Scholar rejected the API key. Check your key and its API access."
QUERY_ERROR = "Semantic Scholar rejected the search query. Check the query syntax."
LIMIT_ERROR = "The search exceeds the Semantic Scholar bulk limit. Use a more specific search query."
