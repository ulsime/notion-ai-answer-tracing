# notion-ai-answer-tracing

## Files

- `page_sections.csv`: the cleaned Notion export (120 pages), one row per section: `section_id`, `page_id`, `section_text`.
- `AI Answer Complaint Questions (25 complaints).csv`: the 25 complaints, unchanged.

## Section size: 20 to 60 words

Why: one complete answer, such as a refund rule with its exception, takes 20 to 35 words in these pages, so 60 holds a whole answer and 20 stops a rule being cut from its exception.

How it is applied:

- A page of 60 words or less stays as one section. A longer page is split at its `##` headings into sections of at most 60 words.
- A split piece under 20 words is joined to the piece next to it rather than standing alone.
- A whole page under 20 words is kept as it is (for example PG-049, 6 words), because sections never join text from two pages.

Measured on the cleaned pages (headings not counted):

| What | Words |
|---|---|
| One heading section, median | 14 |
| One heading section, longest | 40 |
| PG-002 "Eligibility" (refund window only) | 13 |
| PG-002 "Eligibility" + "Monthly plans" (window + exception) | 24 |
| PG-099 "Eligibility" (window + exception) | 32 |
| PG-097 "Before you start" | 27 |
| Longest page | 40 |

Result: no page goes over 60 words, so every page is one section today (`PG-xxx#1`). 27 pages are under 20 words and stay whole under the rule above.
